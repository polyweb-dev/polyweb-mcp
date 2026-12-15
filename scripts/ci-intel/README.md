# CI Intelligence (Phase 1)

Out-of-band collector that joins GCP Compute Engine Audit Logs, Woodpecker CI
pipelines/workflows/steps, and existing Gitea `reports.zip` artifacts into a
dedicated ClickHouse database (`ci_intel`) for cost, runtime, reliability,
right-sizing, and quality analytics.

- **Zero CI impact:** runs as a separate user systemd timer (`ci-intel-sync.timer`);
  ClickHouse outages never block or touch Woodpecker or `gcp-ci-autoscaler`.
- **Zero CI report expansion:** parses existing compact JSON/XML/CSV artifacts
  already uploaded to Gitea (`ci-metrics/*.json`, `junit/*.xml`, `coverage.json`,
  `mutation/summary.json`, Stryker `mutation.json`, `*-crap.json`,
  `routing_latency_offline.csv`).
- **Zero external dependencies:** Python 3.11+ standard library only.

## Files

- `schema.sql`: idempotent ClickHouse DDL for `ci_intel` tables and `v_*` views.
- `pricing.py`: GCP machine specs + Spot/On-Demand/disk/IP list pricing and 60s-minimum billing math.
- `parsers.py`: pure GCP Audit Log aggregator, Gitea `reports.zip` parser, VM-to-workflow matcher, and cost amortization.
- `clickhouse_client.py`: minimal HTTP `JSONEachRow` ClickHouse client.
- `sync.py`: CLI supporting `--init-schema`, `--backfill --days N`, `--incremental`, and `--dry-run`.
- `build_dashboards.py`: generates Grafana dashboards under `dashboards/` and `~/Programs/grafana/dashboards/`.
- `build_machine_pricing.py`: generates only **CI Machine Pricing & Job Placements**.
  Reads allowed machines and preference order from `workers.toml`, and job labels
  from `.woodpecker/*.yaml`. Rebuild after changing either. Its profile charts
  compare total hourly Spot cost; the catalog splits compute, boot disk and IPv4.
  Historical panels show actual job/shard placement counts, shares, workers and
  zones. Short region names are used on charts; tables retain exact region IDs.
  Placement counts use Grafana's Bar gauge panel with labeled rows and exact
  totals, avoiding chart-axis sizing at normal dashboard height and in expanded view.
- `test_ci_intel.py`: unit tests (`python3 -m unittest discover -s scripts/ci-intel -p 'test_*.py' -v`).

## VPS Deployment (`~/Programs/ci-intel/`)

Secrets live only in mode-600 files under `~/Programs/ci-intel/private/` (never committed):
- `private/clickhouse-writer-password` (`ci_intel_writer`, scoped to `ci_intel.*` without `DROP TABLE`)
- `private/clickhouse-reader-password` (`ci_intel_reader`, read-only `SELECT` on `ci_intel.*`, used by Grafana)
- `private/grafana-admin-password` (Grafana `admin` login)

```bash
# Install / update from repo root
install -m 755 scripts/ci-intel/sync.py ~/Programs/ci-intel/sync.py
install -m 644 scripts/ci-intel/{schema.sql,pricing.py,parsers.py,clickhouse_client.py} ~/Programs/ci-intel/
python3 scripts/ci-intel/build_dashboards.py

# Initialize schema / seed pricing
python3 ~/Programs/ci-intel/sync.py --init-schema

# One-time historical backfill
python3 ~/Programs/ci-intel/sync.py --backfill --days 60

# Incremental sync (also run every 10 minutes by ci-intel-sync.timer)
python3 ~/Programs/ci-intel/sync.py --incremental --hours 24
```

## Phase 2 Roadmap (Next)

Once Phase 1 metrics are verified:
1. Upgrade `scripts/gcp-ci-worker/worker.py` to emit structured JSON on `create`/`destroy` and add `profile=<profile>` GCP labels.
2. Upgrade `scripts/gcp-ci-worker/autoscaler.py` to emit non-blocking, locally spooled lifecycle + live queue/vCPU-quota events to `ci_intel.provisioner_events` (fail-open: never blocks provisioning).
3. Record `zone` alongside `machine_type` in `scripts/ci/run-and-log.sh`.
