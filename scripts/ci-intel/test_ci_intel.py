"""Unit tests for Phase 1 CI Intelligence pricing, parsers, and VM cost attribution."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import build_dashboards
import build_machine_pricing
import clickhouse_client
import parsers
import pricing
import ship_telemetry


class PricingTests(unittest.TestCase):
    def test_parse_machine_spec_shapes(self) -> None:
        self.assertEqual(
            pricing.parse_machine_spec("zones/northamerica-northeast2-a/machineTypes/n2-highcpu-16"),
            pricing.MachineSpec("n2-highcpu-16", "n2", 16, 16.0),
        )
        self.assertEqual(
            pricing.parse_machine_spec("c3d-highcpu-60"),
            pricing.MachineSpec("c3d-highcpu-60", "c3d", 60, 120.0),
        )
        self.assertEqual(
            pricing.parse_machine_spec("n2-custom-8-16384"),
            pricing.MachineSpec("n2-custom-8-16384", "n2", 8, 16.0),
        )
        self.assertEqual(
            pricing.parse_machine_spec("e2-standard-4"),
            pricing.MachineSpec("e2-standard-4", "e2", 4, 16.0),
        )

    def test_minimum_60s_billing_and_components(self) -> None:
        short = pricing.estimate_vm_cost(
            duration_seconds=12.0,
            vcpus=16,
            memory_gb=16.0,
            boot_disk_gb=20,
            boot_disk_type="pd-balanced",
            region="northamerica-northeast2",
            machine_family="n2",
            provisioning_model="SPOT",
        )
        exact_min = pricing.estimate_vm_cost(
            duration_seconds=60.0,
            vcpus=16,
            memory_gb=16.0,
            boot_disk_gb=20,
            boot_disk_type="pd-balanced",
            region="northamerica-northeast2",
            machine_family="n2",
            provisioning_model="SPOT",
        )
        self.assertEqual(short.billed_seconds, 60.0)
        self.assertEqual(short.total_usd, exact_min.total_usd)
        self.assertGreater(short.compute_usd, 0.0)
        self.assertGreater(short.disk_usd, 0.0)
        self.assertGreater(short.ip_usd, 0.0)


class AuditLogAndJoinTests(unittest.TestCase):
    def test_aggregate_insert_delete_and_preempted(self) -> None:
        entries = [
            {
                "timestamp": "2026-12-13T10:00:00Z",
                "operation": {"first": True},
                "resource": {"labels": {"zone": "northamerica-northeast2-a", "instance_id": "111"}},
                "protoPayload": {
                    "methodName": "v1.compute.instances.insert",
                    "resourceName": "projects/p/zones/northamerica-northeast2-a/instances/gcp-spot-standard-100",
                    "request": {
                        "machineType": ".../n2-highcpu-16",
                        "scheduling": {"provisioningModel": "SPOT", "maxRunDuration": {"seconds": "3600"}},
                        "disks": [{"initializeParams": {"diskSizeGb": "20", "diskType": ".../pd-balanced", "sourceImage": ".../woodpecker-ci-worker-ts11064-20gb"}}],
                    },
                },
            },
            {
                "timestamp": "2026-12-13T10:10:00Z",
                "operation": {"last": True},
                "resource": {"labels": {"zone": "northamerica-northeast2-a", "instance_id": "111"}},
                "protoPayload": {
                    "methodName": "v1.compute.instances.delete",
                    "resourceName": "projects/p/zones/northamerica-northeast2-a/instances/gcp-spot-standard-100",
                },
            },
            {
                "timestamp": "2026-12-13T11:00:00Z",
                "operation": {"first": True},
                "resource": {"labels": {"zone": "northamerica-northeast2-a", "instance_id": "222"}},
                "protoPayload": {
                    "methodName": "v1.compute.instances.insert",
                    "resourceName": "projects/p/zones/northamerica-northeast2-a/instances/gcp-spot-mutation-200",
                    "request": {
                        "machineType": ".../n2-highcpu-64",
                        "scheduling": {"provisioningModel": "SPOT", "maxRunDuration": {"seconds": "7200"}},
                    },
                },
            },
            {
                "timestamp": "2026-12-13T11:05:00Z",
                "resource": {"labels": {"zone": "northamerica-northeast2-a", "instance_id": "222"}},
                "protoPayload": {
                    "methodName": "compute.instances.preempted",
                    "resourceName": "projects/p/zones/northamerica-northeast2-a/instances/gcp-spot-mutation-200",
                },
            },
        ]
        vms = parsers.aggregate_gcp_audit_logs(entries)
        self.assertEqual(set(vms.keys()), {"gcp-spot-standard-100", "gcp-spot-mutation-200"})
        self.assertEqual(vms["gcp-spot-standard-100"]["vcpus"], 16)
        self.assertEqual(vms["gcp-spot-standard-100"]["termination_reason"], "deleted")
        self.assertEqual(vms["gcp-spot-mutation-200"]["preempted"], 1)
        self.assertEqual(vms["gcp-spot-mutation-200"]["termination_reason"], "preempted")

        # Match two workflows onto standard VM and verify amortized cost sums to VM total
        t0 = vms["gcp-spot-standard-100"]["created_at"]
        workflows = [
            {
                "workflow_id": 1,
                "workflow_name": "api-unit",
                "agent_id": 50,
                "vm_name": "gcp-spot-standard-100",
                "vm_match_method": "unmatched",
                "started_ts": t0 + 60,
                "finished_ts": t0 + 240,
                "duration_s": 180.0,
                "preempted": 0,
                "direct_cost_usd": 0.0,
                "amortized_cost_usd": 0.0,
            },
            {
                "workflow_id": 2,
                "workflow_name": "ui-quality",
                "agent_id": 50,
                "vm_name": "",
                "vm_match_method": "unmatched",
                "started_ts": t0 + 300,
                "finished_ts": t0 + 480,
                "duration_s": 180.0,
                "preempted": 0,
                "direct_cost_usd": 0.0,
                "amortized_cost_usd": 0.0,
            },
        ]
        parsers.match_workflows_to_vms_and_attribute_costs(vms, workflows, {}, t0 + 1000)
        self.assertEqual(workflows[1]["vm_name"], "gcp-spot-standard-100")
        self.assertEqual(workflows[1]["vm_match_method"], "agent_id_group")
        vm_total = vms["gcp-spot-standard-100"]["estimated_total_cost_usd"]
        self.assertAlmostEqual(
            workflows[0]["amortized_cost_usd"] + workflows[1]["amortized_cost_usd"],
            vm_total,
            places=5,
        )
        self.assertEqual(vms["gcp-spot-standard-100"]["active_seconds"], 360.0)
        self.assertEqual(vms["gcp-spot-standard-100"]["idle_seconds"], 240.0)

    def test_failed_stockout_insert_is_excluded(self) -> None:
        entries = [
            {
                "timestamp": "2026-11-03T01:36:43Z",
                "severity": "NOTICE",
                "operation": {"id": "op-stockout", "first": True},
                "resource": {"labels": {"zone": "us-central1-a"}},
                "protoPayload": {
                    "methodName": "v1.compute.instances.insert",
                    "resourceName": "projects/p/zones/us-central1-a/instances/gcp-spot-mutation-999",
                    "request": {"machineType": ".../c3d-highcpu-60"},
                    "status": {},
                },
            },
            {
                "timestamp": "2026-11-03T01:36:47Z",
                "severity": "ERROR",
                "operation": {"id": "op-stockout", "last": True},
                "resource": {"labels": {"zone": "us-central1-a"}},
                "protoPayload": {
                    "methodName": "v1.compute.instances.insert",
                    "resourceName": "projects/p/zones/us-central1-a/instances/gcp-spot-mutation-999",
                    "status": {"code": 8, "message": "ZONE_RESOURCE_POOL_EXHAUSTED"},
                },
            },
        ]
        vms = parsers.aggregate_gcp_audit_logs(entries)
        self.assertEqual(vms, {})


class GiteaZipParserTests(unittest.TestCase):
    def test_parse_report_zip_all_modalities(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "ci-metadata.json",
                json.dumps(
                    {
                        "CI_REPO": "polyweb-dev/polyweb-mcp",
                        "CI_PIPELINE_NUMBER": "1105",
                        "CI_COMMIT_BRANCH": "main",
                        "CI_COMMIT_SHA": "abc123",
                        "workflow": "api-unit",
                    }
                ),
            )
            zf.writestr(
                "test_reports/ci-metrics/unit-tests.json",
                json.dumps({"step": "unit-tests", "machine": "gcp-spot-standard-1", "wall_ms": 5000, "cpu_ms": 40000, "cpus": 16}),
            )
            zf.writestr(
                "test_reports/junit/api-unit.xml",
                '<testsuite tests="2" failures="1">'
                '<testcase classname="a.b" name="t_pass" time="0.2"><properties><property name="metric.wall_s" value="0.21"/><property name="metric.cpu_s" value="0.15"/></properties></testcase>'
                '<testcase classname="a.b" name="t_fail" time="0.5"><failure type="AssertionError">boom</failure></testcase>'
                "</testsuite>",
            )
            zf.writestr(
                "coverage/backend/unit/coverage.json",
                json.dumps({"totals": {"percent_statements_covered": 77.1, "percent_branches_covered": 62.8, "num_statements": 100, "covered_lines": 77}}),
            )
            zf.writestr(
                "test_reports/crap/backend-crap.json",
                json.dumps({"threshold": 30.0, "functions": 4153, "above_threshold_count": 2, "unscored_count": 0}),
            )
            zf.writestr(
                "test_reports/routing_latency_offline.csv",
                "phase,added_ms,status\nwarmup,99.0,ok\nmeasure,10.0,ok\nmeasure,20.0,ok\nmeasure,30.0,ok\n",
            )
        parsed = parsers.parse_gitea_report_zip(
            buf.getvalue(), "polyweb-api-unit", "pipeline-1105-r0-12345"
        )
        self.assertEqual(len(parsed["step_metrics"]), 1)
        by_scope = {s["suite_scope"]: s for s in parsed["quality_snapshots"]}
        self.assertEqual(by_scope["api-unit"]["tests_total"], 2)
        self.assertEqual(by_scope["api-unit"]["tests_failed"], 1)
        self.assertAlmostEqual(by_scope["coverage-unit"]["line_coverage_pct"], 77.1)
        self.assertEqual(by_scope["backend-crap"]["crap_above_threshold"], 2)
        self.assertAlmostEqual(by_scope["routing-latency-offline"]["latency_p50_ms"], 20.0)
        self.assertEqual(len(parsed["test_highlights"]), 2)


class ShipTelemetryTests(unittest.TestCase):
    def test_drain_retains_spool_on_clickhouse_outage_and_flushes_on_recovery(self) -> None:
        class FlakyClickHouse:
            def __init__(self) -> None:
                self.fail = True
                self.inserted: list[tuple[str, list[dict]]] = []

            def insert_json_rows(self, table: str, rows: list[dict], batch_size: int = 2000) -> int:
                if self.fail:
                    raise clickhouse_client.ClickHouseError("connection refused")
                self.inserted.append((table, list(rows)))
                return len(rows)

        with tempfile.TemporaryDirectory() as tmp:
            spool = Path(tmp) / ".telemetry_spool.jsonl"
            spool.write_text(
                json.dumps({"kind": "provisioner_event", "payload": {"event_type": "spawn_ok", "vm_name": "vm-1", "profile": "small", "vcpus": 4}})
                + "\n"
                + json.dumps({"kind": "fleet_snapshot", "payload": {"active_workers": 1, "used_vcpus": 4, "max_vcpus": 64}})
                + "\n",
                encoding="utf-8",
            )
            ch = FlakyClickHouse()
            # Outage: rotates spool and keeps drain file intact without crashing
            ev, sn = ship_telemetry.drain_once(spool, ch)  # type: ignore[arg-type]
            self.assertEqual((ev, sn), (0, 0))
            self.assertEqual(len(list(Path(tmp).glob(".telemetry_spool.draining.*.jsonl"))), 1)

            # Recovery: flushes both tables and deletes drain file
            ch.fail = False
            ev, sn = ship_telemetry.drain_once(spool, ch)  # type: ignore[arg-type]
            self.assertEqual((ev, sn), (1, 1))
            self.assertEqual(len(list(Path(tmp).glob(".telemetry_spool.draining.*.jsonl"))), 0)
            self.assertEqual([t for t, _ in ch.inserted], ["ci_intel.provisioner_events", "ci_intel.fleet_snapshots"])


class DashboardBuilderTests(unittest.TestCase):
    def test_machine_catalog_follows_policy_order_and_workflow_labels(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "workers.toml"
            config.write_text(
                '[gcp]\nboot_disk_size = "30GB"\n'
                '[profiles.mutation]\nsize_label = "heavy"\n'
                'candidates = ["n2-highcpu-64@asia-south2", '
                '"n2-highcpu-64@northamerica-northeast2"]\n'
                '[profiles.combined]\nsize_label = "*"\n'
                'candidates = ["n2-highcpu-64@asia-south2"]\n',
                encoding="utf-8",
            )
            (root / "api-latency.yaml").write_text(
                "labels:\n  size: heavy\n  provider: gcp\n\nsteps: {}\n",
                encoding="utf-8",
            )
            rows = build_machine_pricing.machine_candidates(config, root)
        self.assertEqual([r["region"] for r in rows[:2]], [
            "asia-south2", "northamerica-northeast2",
        ])
        self.assertEqual([r["priority"] for r in rows], [1, 2, 1])
        self.assertEqual(rows[0]["jobs"], "api-latency")
        self.assertEqual(rows[0]["disk_gib"], 30)
        self.assertEqual(rows[0]["memory_gib"], 64)
        self.assertEqual(rows[2]["jobs"], "Manual only (any job)")

    def test_dashboards_have_unique_ids_and_no_grid_overlaps(self) -> None:
        dashboards = [
            build_dashboards.build_cost_and_usage_dashboard(),
            build_dashboards.build_perf_and_quality_dashboard(),
            build_dashboards.build_live_fleet_dashboard(),
            build_machine_pricing.build_machine_pricing_dashboard(),
        ]
        for dash in dashboards:
            ids = [p["id"] for p in dash["panels"]]
            self.assertEqual(len(ids), len(set(ids)), f"duplicate panel IDs in {dash['uid']}")
            occupied: set[tuple[int, int]] = set()
            for p in dash["panels"]:
                gp = p["gridPos"]
                for x in range(gp["x"], gp["x"] + gp["w"]):
                    for y in range(gp["y"], gp["y"] + gp["h"]):
                        self.assertNotIn((x, y), occupied, f"grid overlap in {dash['uid']} panel {p['id']}")
                        occupied.add((x, y))

    def test_perf_dashboard_includes_job_runtime_barcharts(self) -> None:
        dash = build_dashboards.build_perf_and_quality_dashboard()
        by_id = {p["id"]: p for p in dash["panels"]}
        self.assertEqual(by_id[8]["type"], "barchart")
        self.assertIn("avgOrNullIf(duration_s, rn <= 5)", by_id[8]["targets"][0]["rawSql"])
        self.assertIn("quantile(0.95)(duration_s)", by_id[8]["targets"][0]["rawSql"])
        self.assertEqual(by_id[9]["type"], "barchart")
        self.assertIn("avgOrNullIf(duration_s, rn = 5)", by_id[9]["targets"][0]["rawSql"])
        self.assertIn("avgOrNullIf(duration_s, rn = 1)", by_id[9]["targets"][0]["rawSql"])
        var_names = [v["name"] for v in dash["templating"]["list"]]
        self.assertEqual(var_names, ["repo", "workflow", "status"])


if __name__ == "__main__":
    unittest.main()
