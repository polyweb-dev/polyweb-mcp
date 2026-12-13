-- CI Intelligence ClickHouse schema (database: ci_intel)
-- Idempotent DDL; safe to re-run. All fact tables use ReplacingMergeTree(updated_at)
-- so both historical backfills and overlapping incremental syncs stay idempotent.

CREATE DATABASE IF NOT EXISTS ci_intel;

CREATE TABLE IF NOT EXISTS ci_intel.gcp_pricing
(
    region LowCardinality(String),
    machine_family LowCardinality(String),
    provisioning_model LowCardinality(String),
    effective_from Date,
    vcpu_usd_per_hour Float64,
    ram_gib_usd_per_hour Float64,
    pd_balanced_gib_usd_per_month Float64,
    pd_standard_gib_usd_per_month Float64,
    pd_ssd_gib_usd_per_month Float64,
    external_ip_usd_per_hour Float64,
    notes String,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (region, machine_family, provisioning_model, effective_from);

CREATE TABLE IF NOT EXISTS ci_intel.vm_instances
(
    vm_name String,
    gcp_instance_id String,
    profile LowCardinality(String),
    machine_type LowCardinality(String),
    machine_family LowCardinality(String),
    vcpus UInt16,
    memory_gb Float32,
    boot_disk_gb UInt16,
    boot_disk_type LowCardinality(String),
    image_family LowCardinality(String),
    region LowCardinality(String),
    zone LowCardinality(String),
    provisioning_model LowCardinality(String),
    max_run_duration_s UInt32,
    created_at DateTime64(3, 'UTC'),
    deleted_at Nullable(DateTime64(3, 'UTC')),
    billed_seconds Float64,
    active_seconds Float64,
    idle_seconds Float64,
    workflows_run UInt16,
    preempted UInt8,
    termination_reason LowCardinality(String),
    estimated_compute_cost_usd Float64,
    estimated_disk_cost_usd Float64,
    estimated_ip_cost_usd Float64,
    estimated_total_cost_usd Float64,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
PARTITION BY toYYYYMM(created_at)
ORDER BY (vm_name, created_at);

CREATE TABLE IF NOT EXISTS ci_intel.workflow_runs
(
    repo_id UInt32,
    repo_full_name LowCardinality(String),
    pipeline_id UInt64,
    pipeline_number UInt32,
    workflow_id UInt64,
    workflow_pid UInt32,
    workflow_name LowCardinality(String),
    shard LowCardinality(String),
    branch String,
    commit_sha String,
    event LowCardinality(String),
    author LowCardinality(String),
    reruns UInt16,
    status LowCardinality(String),
    created_at DateTime64(3, 'UTC'),
    started_at Nullable(DateTime64(3, 'UTC')),
    finished_at Nullable(DateTime64(3, 'UTC')),
    queue_wait_s Float64,
    duration_s Float64,
    agent_id Int64,
    vm_name String,
    vm_match_method LowCardinality(String),
    profile LowCardinality(String),
    machine_type LowCardinality(String),
    vcpus UInt16,
    region LowCardinality(String),
    zone LowCardinality(String),
    preempted UInt8,
    timed_out UInt8,
    tests_total UInt32,
    tests_failed UInt32,
    tests_skipped UInt32,
    direct_cost_usd Float64,
    amortized_cost_usd Float64,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
PARTITION BY toYYYYMM(created_at)
ORDER BY (repo_id, pipeline_number, workflow_id);

CREATE TABLE IF NOT EXISTS ci_intel.step_metrics
(
    repo_id UInt32,
    repo_full_name LowCardinality(String),
    pipeline_number UInt32,
    workflow_id UInt64,
    workflow_name LowCardinality(String),
    shard LowCardinality(String),
    step_id UInt64,
    step_name LowCardinality(String),
    step_type LowCardinality(String),
    state LowCardinality(String),
    exit_code Int32,
    started_at DateTime64(3, 'UTC'),
    finished_at Nullable(DateTime64(3, 'UTC')),
    duration_s Float64,
    vm_name String,
    machine_type LowCardinality(String),
    cpu_model LowCardinality(String),
    cpus UInt16,
    wall_ms UInt64,
    cpu_ms UInt64,
    cpu_user_ms UInt64,
    cpu_system_ms UInt64,
    cpu_util_pct Float32,
    cpu_throttled_ms UInt64,
    memory_peak_mb Float32,
    oom_kills UInt32,
    io_read_mb Float32,
    io_write_mb Float32,
    cpu_stall_ms UInt64,
    memory_stall_ms UInt64,
    io_stall_ms UInt64,
    timed_out UInt8,
    has_cgroup_metrics UInt8,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
PARTITION BY toYYYYMM(started_at)
ORDER BY (repo_id, pipeline_number, workflow_id, step_id, step_name);

CREATE TABLE IF NOT EXISTS ci_intel.quality_snapshots
(
    repo_full_name LowCardinality(String),
    pipeline_number UInt32,
    workflow_name LowCardinality(String),
    shard LowCardinality(String),
    suite_scope LowCardinality(String),
    branch String,
    commit_sha String,
    recorded_at DateTime64(3, 'UTC'),
    tests_total UInt32,
    tests_passed UInt32,
    tests_failed UInt32,
    tests_errors UInt32,
    tests_skipped UInt32,
    tests_duration_s Float64,
    line_coverage_pct Nullable(Float32),
    branch_coverage_pct Nullable(Float32),
    statements_total UInt32,
    statements_covered UInt32,
    mutants_total UInt32,
    mutants_killed UInt32,
    mutants_survived UInt32,
    mutants_timeout UInt32,
    mutants_no_coverage UInt32,
    mutation_score_pct Nullable(Float32),
    covered_mutation_score_pct Nullable(Float32),
    crap_functions_total UInt32,
    crap_above_threshold UInt32,
    crap_unscored UInt32,
    crap_threshold Float32,
    latency_p50_ms Nullable(Float32),
    latency_p90_ms Nullable(Float32),
    latency_p95_ms Nullable(Float32),
    latency_p99_ms Nullable(Float32),
    latency_samples UInt32,
    artifact_version String,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
PARTITION BY toYYYYMM(recorded_at)
ORDER BY (repo_full_name, pipeline_number, workflow_name, shard, suite_scope);

-- Compact highlight table: only failed/errored/skipped tests + top slowest tests per run.
-- Keeps ClickHouse well within its 2 GiB RAM cap while giving flake & slow-test trends.
CREATE TABLE IF NOT EXISTS ci_intel.test_case_highlights
(
    run_date Date,
    recorded_at DateTime64(3, 'UTC'),
    repo_full_name LowCardinality(String),
    pipeline_number UInt32,
    workflow_name LowCardinality(String),
    shard LowCardinality(String),
    suite_scope LowCardinality(String),
    branch String,
    classname String,
    test_name String,
    outcome LowCardinality(String),
    reason LowCardinality(String),
    wall_s Float64,
    cpu_s Nullable(Float64),
    cpu_ratio Nullable(Float32),
    rss_mib Nullable(Float32),
    disk_read_mib Nullable(Float32),
    disk_write_mib Nullable(Float32),
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
PARTITION BY toYYYYMM(run_date)
ORDER BY (repo_full_name, pipeline_number, workflow_name, shard, suite_scope, classname, test_name)
TTL run_date + INTERVAL 90 DAY;

CREATE TABLE IF NOT EXISTS ci_intel.gcp_billing_actuals
(
    usage_date Date,
    invoice_month LowCardinality(String),
    project_id LowCardinality(String),
    service_description LowCardinality(String),
    sku_id LowCardinality(String),
    sku_description String,
    region LowCardinality(String),
    currency LowCardinality(String),
    usage_amount Float64,
    usage_unit LowCardinality(String),
    gross_cost Float64,
    credits Float64,
    net_cost Float64,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
PARTITION BY toYYYYMM(usage_date)
ORDER BY (usage_date, invoice_month, project_id, sku_id, region, currency);

CREATE TABLE IF NOT EXISTS ci_intel.sync_state
(
    source_key String,
    watermark String,
    items_processed UInt64,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (source_key);

-- Phase 2 live provisioner telemetry (append-only, 90-day TTL)
CREATE TABLE IF NOT EXISTS ci_intel.provisioner_events
(
    event_ts DateTime64(3, 'UTC'),
    event_type LowCardinality(String),
    vm_name String,
    profile LowCardinality(String),
    machine_type LowCardinality(String),
    vcpus UInt16,
    region LowCardinality(String),
    zone LowCardinality(String),
    reason LowCardinality(String),
    duration_s Float64,
    fallback_attempts UInt16,
    pipeline_number UInt32,
    workflow_name LowCardinality(String),
    detail String
)
ENGINE = MergeTree()
PARTITION BY toYYYYMM(event_ts)
ORDER BY (event_ts, event_type, vm_name)
TTL toDate(event_ts) + INTERVAL 90 DAY;

CREATE TABLE IF NOT EXISTS ci_intel.fleet_snapshots
(
    snapshot_ts DateTime64(3, 'UTC'),
    active_workers UInt16,
    busy_workers UInt16,
    idle_workers UInt16,
    draining_workers UInt16,
    used_vcpus UInt16,
    max_vcpus UInt16,
    pending_total UInt16,
    pending_small UInt16,
    pending_medium UInt16,
    pending_standard UInt16,
    pending_heavy UInt16,
    running_total UInt16,
    quota_blocked UInt8,
    paused UInt8
)
ENGINE = MergeTree()
PARTITION BY toYYYYMM(snapshot_ts)
ORDER BY (snapshot_ts)
TTL toDate(snapshot_ts) + INTERVAL 90 DAY;

-- Deduplicated views (FINAL) for Grafana & ad-hoc SQL queries.
CREATE VIEW IF NOT EXISTS ci_intel.v_gcp_pricing AS
SELECT * FROM ci_intel.gcp_pricing FINAL;

CREATE VIEW IF NOT EXISTS ci_intel.v_gcp_billing_actuals AS
SELECT * FROM ci_intel.gcp_billing_actuals FINAL;

CREATE VIEW IF NOT EXISTS ci_intel.v_vm_instances AS
SELECT * FROM ci_intel.vm_instances FINAL;

CREATE VIEW IF NOT EXISTS ci_intel.v_workflow_runs AS
SELECT * FROM ci_intel.workflow_runs FINAL;

CREATE VIEW IF NOT EXISTS ci_intel.v_step_metrics AS
SELECT * FROM ci_intel.step_metrics FINAL;

CREATE VIEW IF NOT EXISTS ci_intel.v_quality_snapshots AS
SELECT * FROM ci_intel.quality_snapshots FINAL;

CREATE VIEW IF NOT EXISTS ci_intel.v_test_case_highlights AS
SELECT * FROM ci_intel.test_case_highlights FINAL;
