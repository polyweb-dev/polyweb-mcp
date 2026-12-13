#!/usr/bin/env python3
"""Fail-open telemetry shipper: drains autoscaler JSONL spool into ClickHouse ci_intel.

Runs completely out-of-band from gcp-ci-autoscaler. If ClickHouse is unreachable,
spooled files remain on disk (capped at MAX_RETAINED_BYTES) and flush automatically
once ClickHouse recovers, with zero impact on CI VM provisioning.

Zero external dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import clickhouse_client
import sync

DEFAULT_SPOOL = Path("/home/administrator/Programs/gcp-ci-worker/.telemetry_spool.jsonl")
DRAIN_PREFIX = ".telemetry_spool.draining."
MAX_RETAINED_BYTES = 10 * 1024 * 1024

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("ci-intel-shipper")

RUNNING = True


def _handle_signal(signum: int, frame: Any) -> None:
    global RUNNING
    logger.info("Shutting down ci-intel-shipper...")
    RUNNING = False


def _fmt_ts(val: Any) -> str:
    if isinstance(val, str) and val.strip():
        return val.strip()
    ts = float(val) if val else time.time()
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def normalize_event(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_ts": _fmt_ts(raw.get("event_ts") or raw.get("ts")),
        "event_type": str(raw.get("event_type") or "unknown")[:64],
        "vm_name": str(raw.get("vm_name") or "")[:128],
        "profile": str(raw.get("profile") or "")[:32],
        "machine_type": str(raw.get("machine_type") or "")[:64],
        "vcpus": max(0, int(raw.get("vcpus") or 0)),
        "region": str(raw.get("region") or "")[:64],
        "zone": str(raw.get("zone") or "")[:64],
        "reason": str(raw.get("reason") or "")[:64],
        "duration_s": round(max(0.0, float(raw.get("duration_s") or 0.0)), 3),
        "fallback_attempts": max(0, int(raw.get("fallback_attempts") or 0)),
        "pipeline_number": max(0, int(raw.get("pipeline_number") or 0)),
        "workflow_name": str(raw.get("workflow_name") or "")[:128],
        "detail": str(raw.get("detail") or "")[:500],
    }


def normalize_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "snapshot_ts": _fmt_ts(raw.get("snapshot_ts") or raw.get("ts")),
        "active_workers": max(0, int(raw.get("active_workers") or 0)),
        "busy_workers": max(0, int(raw.get("busy_workers") or 0)),
        "idle_workers": max(0, int(raw.get("idle_workers") or 0)),
        "draining_workers": max(0, int(raw.get("draining_workers") or 0)),
        "used_vcpus": max(0, int(raw.get("used_vcpus") or 0)),
        "max_vcpus": max(0, int(raw.get("max_vcpus") or 0)),
        "pending_total": max(0, int(raw.get("pending_total") or 0)),
        "pending_small": max(0, int(raw.get("pending_small") or 0)),
        "pending_medium": max(0, int(raw.get("pending_medium") or 0)),
        "pending_standard": max(0, int(raw.get("pending_standard") or 0)),
        "pending_heavy": max(0, int(raw.get("pending_heavy") or 0)),
        "running_total": max(0, int(raw.get("running_total") or 0)),
        "quota_blocked": 1 if raw.get("quota_blocked") else 0,
        "paused": 1 if raw.get("paused") else 0,
    }


def rotate_spool(spool_path: Path) -> Path | None:
    """Atomically rotate active spool file so autoscaler opens a fresh one without blocking."""
    if not spool_path.is_file():
        return None
    try:
        if spool_path.stat().st_size == 0:
            return None
        target = spool_path.parent / f"{DRAIN_PREFIX}{time.time_ns()}.jsonl"
        spool_path.rename(target)
        return target
    except OSError as exc:
        logger.warning("Could not rotate spool %s: %s", spool_path, exc)
        return None


def prune_oversized_drains(spool_dir: Path, max_bytes: int = MAX_RETAINED_BYTES) -> None:
    """Drop oldest unshipped drain files if ClickHouse stays down long enough to exceed cap."""
    drains = sorted(spool_dir.glob(f"{DRAIN_PREFIX}*.jsonl"))
    total = sum(p.stat().st_size for p in drains if p.is_file())
    while drains and total > max_bytes:
        oldest = drains.pop(0)
        try:
            total -= oldest.stat().st_size
            oldest.unlink(missing_ok=True)
            logger.warning("Pruned oldest unshipped telemetry spool %s (cap exceeded).", oldest.name)
        except OSError:
            break


def drain_once(
    spool_path: Path,
    ch: clickhouse_client.ClickHouseClient,
) -> tuple[int, int]:
    """Rotate active spool and ship all pending drain files to ClickHouse."""
    rotate_spool(spool_path)
    if not spool_path.parent.is_dir():
        return 0, 0

    drains = sorted(spool_path.parent.glob(f"{DRAIN_PREFIX}*.jsonl"))
    total_events = 0
    total_snaps = 0

    for drain_file in drains:
        events: list[dict[str, Any]] = []
        snaps: list[dict[str, Any]] = []
        try:
            text = drain_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.warning("Could not read drain file %s: %s", drain_file, exc)
            continue

        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            kind = rec.get("kind")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
            if kind == "fleet_snapshot":
                snaps.append(normalize_snapshot(payload))
            elif kind == "provisioner_event":
                events.append(normalize_event(payload))

        try:
            if events:
                ch.insert_json_rows("ci_intel.provisioner_events", events)
                total_events += len(events)
            if snaps:
                ch.insert_json_rows("ci_intel.fleet_snapshots", snaps)
                total_snaps += len(snaps)
            drain_file.unlink(missing_ok=True)
        except clickhouse_client.ClickHouseError as exc:
            logger.warning(
                "ClickHouse unavailable while shipping %s (%s); keeping spool for retry.",
                drain_file.name,
                exc,
            )
            prune_oversized_drains(spool_path.parent)
            break

    return total_events, total_snaps


def main() -> int:
    parser = argparse.ArgumentParser(description="Ship autoscaler telemetry spool to ClickHouse")
    parser.add_argument("--spool", default=str(DEFAULT_SPOOL), help="Path to telemetry JSONL spool")
    parser.add_argument("--interval", type=int, default=15, help="Poll interval seconds")
    parser.add_argument("--once", action="store_true", help="Drain once and exit")
    args = parser.parse_args()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    cfg = sync.load_config()
    ch = clickhouse_client.ClickHouseClient(
        url=cfg["CLICKHOUSE_URL"],
        user=cfg["CLICKHOUSE_USER"],
        password=cfg.get("CLICKHOUSE_WRITER_PASSWORD", ""),
        database=cfg["CLICKHOUSE_DATABASE"],
        timeout=10.0,
    )
    spool_path = Path(args.spool)

    if args.once:
        ev, sn = drain_once(spool_path, ch)
        if ev or sn:
            logger.info("Shipped %d provisioner events and %d fleet snapshots.", ev, sn)
        return 0

    logger.info("Starting ci-intel-shipper watching %s (interval=%ds)...", spool_path, args.interval)
    while RUNNING:
        ev, sn = drain_once(spool_path, ch)
        if ev or sn:
            logger.info("Shipped %d provisioner events and %d fleet snapshots.", ev, sn)
        for _ in range(max(1, args.interval)):
            if not RUNNING:
                break
            time.sleep(1)
    logger.info("ci-intel-shipper stopped cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
