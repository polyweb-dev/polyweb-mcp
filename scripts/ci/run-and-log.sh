#!/usr/bin/env bash
# Run one CI step command: preserve its exit status and raw log, convert CR
# progress for Woodpecker, enforce the fixed CI time limit, and record the
# step's resource use (layer 3 metrics, language agnostic).
#
#   run-and-log.sh <log-file> <command> [args...]
#
# Time limit. No CI job may outlive its worker VM. A GCP worker VM deletes itself
# a fixed time after boot: its profile's lifetime_minutes in
# scripts/gcp-ci-worker/workers.toml (60 minutes by default, 120 for mutation),
# which worker.py also writes to the VM metadata key ci-lifetime-minutes. Anywhere
# else the job limit is 60 minutes. A step gets at most the job limit minus 5
# minutes (CI_STEP_LIMIT_MARGIN_SECONDS), which leaves room for the clone and the
# artifact upload. CI_STEP_TIMEOUT_SECONDS may lower the limit, never raise it.
# On a GCP worker the step also stops 2 minutes before the VM's own deadline,
# which matters on a reused VM. Either way the step ends with exit status 124 and
# a CI_TIME_LIMIT_EXCEEDED banner instead of disappearing with its VM.
#
# Metrics. The step's cgroup (the step container in CI) gives CPU time,
# throttling, peak memory, OOM kills, disk I/O and pressure stall time. They
# are printed to stderr and written as JSON to
# ${CI_METRICS_DIR:-test_reports/ci-metrics}/<log name>.json. Outside a
# container the cgroup is the caller's whole session; run the command under
# `systemd-run --user --scope` for isolated numbers. CI_JOB_METRICS=0 skips them.
set -euo pipefail
log_file=$1
shift

readonly DEFAULT_JOB_LIMIT_MINUTES=60
readonly MAX_JOB_LIMIT_MINUTES=120
readonly CI_STEP_LIMIT_MARGIN_SECONDS=300
readonly VM_DEADLINE_MARGIN_SECONDS=120

if [[ -n "${CI_STEP_TIMEOUT_SECONDS:-}" ]]; then
  if [[ ! "$CI_STEP_TIMEOUT_SECONDS" =~ ^[0-9]+$ || "$CI_STEP_TIMEOUT_SECONDS" -lt 1 ]]; then
    echo "CI_STEP_TIMEOUT_SECONDS must be a positive whole number of seconds" >&2
    exit 2
  fi
fi
# Worker names come from scripts/gcp-ci-worker; /proc/uptime is the VM's.
# Woodpecker sets CI_MACHINE to the agent's hostname (the VM name on a GCP
# worker) when the step runs, though it is empty when the pipeline is compiled.
# Without it, in CI, ask the GCP metadata server for the name. On a GCP worker
# the metadata server also gives the machine type and the VM's lifetime; the
# requests are plain bash, so they work in any image.
gcp_metadata() {
  CI_GCP_METADATA_ADDRESS=${CI_GCP_METADATA_ADDRESS:-} METADATA_PATH=$1 timeout 2 bash -c '
    exec 3<>"/dev/tcp/${CI_GCP_METADATA_ADDRESS:-169.254.169.254/80}" || exit 1
    printf "GET /computeMetadata/v1/instance/%s HTTP/1.0\r\nHost: metadata.google.internal\r\nMetadata-Flavor: Google\r\n\r\n" "$METADATA_PATH" >&3
    tail -n 1 <&3' 2>/dev/null | tr -cd "A-Za-z0-9._/-" || true
}
machine=${CI_MACHINE:-}
machine_type=
zone=
job_limit_min=$DEFAULT_JOB_LIMIT_MINUTES
if [[ -z "$machine" && -n "${CI:-}" ]]; then
  machine=$(gcp_metadata name)
fi
case "$machine" in
  gcp-spot-* | gcp-worker-*) on_gcp_worker=true ;;
  *) on_gcp_worker=false ;;
esac
if [[ "$on_gcp_worker" == true && -n "${CI:-}" ]]; then
  machine_type=$(gcp_metadata machine-type)
  machine_type=${machine_type##*/}
  zone=$(gcp_metadata zone)
  zone=${zone##*/}
  # Missing on VMs created before lifetimes were per profile: those live 60 minutes.
  lifetime=$(gcp_metadata attributes/ci-lifetime-minutes)
  if [[ "$lifetime" =~ ^[0-9]{1,3}$ ]] && (( 10#$lifetime >= 1 && 10#$lifetime <= MAX_JOB_LIMIT_MINUTES )); then
    job_limit_min=$(( 10#$lifetime ))
  fi
fi
step_cap_s=$(( job_limit_min * 60 - CI_STEP_LIMIT_MARGIN_SECONDS ))
if (( step_cap_s < 60 )); then step_cap_s=60; fi

limit_s=$step_cap_s
limit_reason="the fixed ${job_limit_min}-minute CI job limit (steps get $((step_cap_s / 60)) minutes)"
if [[ -n "${CI_STEP_TIMEOUT_SECONDS:-}" ]]; then
  if (( CI_STEP_TIMEOUT_SECONDS > step_cap_s )); then
    echo "CI_STEP_TIMEOUT_SECONDS=${CI_STEP_TIMEOUT_SECONDS} exceeds the fixed cap; using ${step_cap_s}" >&2
  else
    limit_s=$CI_STEP_TIMEOUT_SECONDS
    limit_reason="CI_STEP_TIMEOUT_SECONDS=${CI_STEP_TIMEOUT_SECONDS}"
  fi
fi
vm_lifetime_s=
if [[ "$on_gcp_worker" == true ]]; then vm_lifetime_s=$(( job_limit_min * 60 )); fi
if [[ -n "$vm_lifetime_s" && -r /proc/uptime ]]; then
  uptime_s=$(cut -d. -f1 /proc/uptime)
  vm_left_s=$(( vm_lifetime_s - uptime_s - VM_DEADLINE_MARGIN_SECONDS ))
  if (( vm_left_s < limit_s )); then
    limit_s=$(( vm_left_s > 60 ? vm_left_s : 60 ))
    limit_reason="the worker VM's fixed $((vm_lifetime_s / 60))-minute lifetime (the VM has run $((uptime_s / 60)) minutes)"
  fi
fi

metrics=${CI_JOB_METRICS:-1}
cgroup=
if [[ "$metrics" != 0 && -r /proc/self/cgroup ]]; then
  path=$(awk -F: '$1 == "0" { print $3; exit }' /proc/self/cgroup)
  if [[ -n "$path" && -r "/sys/fs/cgroup${path%/}/cpu.stat" ]]; then
    cgroup="/sys/fs/cgroup${path%/}"
  fi
fi

# key value pairs from a flat cgroup file such as cpu.stat or memory.events.
cg_value() {
  awk -v key="$2" '$1 == key { print $2; found = 1; exit } END { if (!found) print 0 }' \
    "$cgroup/$1" 2>/dev/null || echo 0
}
cg_number() { cat "$cgroup/$1" 2>/dev/null || echo 0; }
# Total stall time from a PSI file ("some ... total=<usec>").
cg_stall() {
  awk '$1 == "some" { split($5, total, "="); print total[2]; found = 1 } END { if (!found) print 0 }' \
    "$cgroup/$1" 2>/dev/null || echo 0
}
cg_io() {
  awk -v field="$1" '{ for (i = 2; i <= NF; i++) { split($i, kv, "="); if (kv[1] == field) sum += kv[2] } } END { printf "%.0f\n", sum }' \
    "$cgroup/io.stat" 2>/dev/null || echo 0
}
snapshot() {
  [[ -n "$cgroup" ]] || return 0
  snap_cpu=$(cg_value cpu.stat usage_usec)
  snap_user=$(cg_value cpu.stat user_usec)
  snap_system=$(cg_value cpu.stat system_usec)
  snap_throttled=$(cg_value cpu.stat throttled_usec)
  snap_read=$(cg_io rbytes)
  snap_write=$(cg_io wbytes)
  snap_cpu_stall=$(cg_stall cpu.pressure)
  snap_memory_stall=$(cg_stall memory.pressure)
  snap_io_stall=$(cg_stall io.pressure)
  snap_oom=$(cg_value memory.events oom_kill)
}

started_ns=$(date +%s%N)
snapshot
before=("${snap_cpu:-0}" "${snap_user:-0}" "${snap_system:-0}" "${snap_throttled:-0}" \
  "${snap_read:-0}" "${snap_write:-0}" "${snap_cpu_stall:-0}" "${snap_memory_stall:-0}" \
  "${snap_io_stall:-0}" "${snap_oom:-0}")

# GNU timeout runs the command in its own process group and signals all of it.
set +e
timeout --kill-after=30 "$limit_s" "$@" 2>&1 | tee "$log_file" | stdbuf -oL tr '\r' '\n'
statuses=("${PIPESTATUS[@]}")
set -e
ended_ns=$(date +%s%N)
wall_ms=$(( (ended_ns - started_ns) / 1000000 ))
status=${statuses[0]}
for pipe_status in "${statuses[@]:1}"; do
  if (( status == 0 && pipe_status != 0 )); then status=$pipe_status; fi
done

timed_out=false
if (( statuses[0] == 124 || (statuses[0] == 137 && wall_ms >= limit_s * 1000) )); then
  timed_out=true
  status=124
  banner=$(cat <<EOF

==========================================================================
CI_TIME_LIMIT_EXCEEDED
This step was stopped after $(( wall_ms / 60000 )) minutes by ${limit_reason}.
No CI job on this worker may run longer than ${job_limit_min} minutes; the limit is
fixed so a stalled run cannot hold a worker VM. It is not a test assertion.
Stalls are often intermittent: rerun the pipeline once. If it stops here
again, look at the last output above for the test or command that hung.
Step command: $*
==========================================================================
EOF
)
  printf '%s\n' "$banner" >&2
  printf '%s\n' "$banner" >> "$log_file"
fi

if [[ "$metrics" != 0 ]]; then
  # `times` must run in this shell (a subshell has no children); its second
  # line is the CPU time of every waited-for descendant, as "XmY.YYYs".
  times_file=$(mktemp 2>/dev/null) || times_file=
  if [[ -n "$times_file" ]]; then times > "$times_file"; fi
  # Everything else runs in a subshell: a metrics problem (an odd cgroup
  # value, a full disk) is reported but never changes the step's exit status.
  (
  snapshot
  cpus=$(nproc 2>/dev/null || echo 0)
  # Tells VM families apart (n2 and e2 differ here) without any cloud API.
  cpu_model=$(awk -F': *' '$1 ~ /^model name/ { print $2; exit }' /proc/cpuinfo 2>/dev/null | tr -cd 'A-Za-z0-9 ()@._-')
  cpu_max=none
  memory_max=none
  memory_peak=0
  if [[ -n "$cgroup" ]]; then
    cpu_max=$(cg_number cpu.max | tr ' ' '/')
    memory_max=$(cg_number memory.max)
    memory_peak=$(cg_number memory.peak)
  fi
  shell_times=()
  if [[ -n "$times_file" ]]; then
    read -r -a shell_times < <(awk 'NR == 2 { for (i = 1; i <= 2; i++) { split($i, t, "m"); sub("s", "", t[2]); printf "%.3f ", t[1] * 60 + t[2] } }' "$times_file") || true
  fi
  cpu_ms=$(( (${snap_cpu:-0} - before[0]) / 1000 ))
  utilisation="n/a"
  if [[ -n "$cgroup" ]] && (( wall_ms > 0 && cpus > 0 )); then
    utilisation=$(awk -v c="$cpu_ms" -v w="$wall_ms" -v n="$cpus" 'BEGIN { printf "%.1f%%", 100 * c / (w * n) }')
  fi
  metrics_dir=${CI_METRICS_DIR:-test_reports/ci-metrics}
  name=$(basename -- "$log_file")
  name=${name%.log}
  if mkdir -p "$metrics_dir" 2>/dev/null; then
    cat > "$metrics_dir/$name.json" <<EOF
{
  "schema": "polyweb.ci-step-metrics/1",
  "step": "$name",
  "machine": "$machine",
  "machine_type": "$machine_type",
  "zone": "$zone",
  "cpu_model": "$cpu_model",
  "test_metrics": "${POLYWEB_TEST_METRICS:-0}",
  "exit_status": $status,
  "timed_out": $timed_out,
  "limit_seconds": $limit_s,
  "job_limit_minutes": $job_limit_min,
  "wall_ms": $wall_ms,
  "cpus": $cpus,
  "cgroup": "${cgroup:-}",
  "cpu_ms": $cpu_ms,
  "cpu_user_ms": $(( (${snap_user:-0} - before[1]) / 1000 )),
  "cpu_system_ms": $(( (${snap_system:-0} - before[2]) / 1000 )),
  "cpu_throttled_ms": $(( (${snap_throttled:-0} - before[3]) / 1000 )),
  "cpu_max": "$cpu_max",
  "memory_peak_bytes": $memory_peak,
  "memory_max": "$memory_max",
  "oom_kills": $(( ${snap_oom:-0} - before[9] )),
  "io_read_bytes": $(( ${snap_read:-0} - before[4] )),
  "io_write_bytes": $(( ${snap_write:-0} - before[5] )),
  "cpu_stall_ms": $(( (${snap_cpu_stall:-0} - before[6]) / 1000 )),
  "memory_stall_ms": $(( (${snap_memory_stall:-0} - before[7]) / 1000 )),
  "io_stall_ms": $(( (${snap_io_stall:-0} - before[8]) / 1000 )),
  "children_cpu_user": "${shell_times[0]:-}",
  "children_cpu_system": "${shell_times[1]:-}"
}
EOF
  fi
  {
    echo "--- step metrics ($name) ---"
    echo "wall $(( wall_ms / 1000 )).$(( wall_ms % 1000 / 100 ))s, limit ${limit_s}s, exit ${status}${machine:+, machine $machine}${machine_type:+ ($machine_type)}"
    if [[ -n "$cgroup" ]]; then
      echo "cpu $(( cpu_ms / 1000 ))s on ${cpus} cpus${cpu_model:+ ($cpu_model)} (${utilisation} average use), throttled $(( (${snap_throttled:-0} - before[3]) / 1000 ))ms"
      echo "memory peak $(( memory_peak / 1048576 )) MiB (max ${memory_max}), oom kills $(( ${snap_oom:-0} - before[9] ))"
      echo "disk read $(( (${snap_read:-0} - before[4]) / 1048576 )) MiB, write $(( (${snap_write:-0} - before[5]) / 1048576 )) MiB"
      echo "stall cpu $(( (${snap_cpu_stall:-0} - before[6]) / 1000 ))ms, memory $(( (${snap_memory_stall:-0} - before[7]) / 1000 ))ms, io $(( (${snap_io_stall:-0} - before[8]) / 1000 ))ms"
    else
      echo "no readable cgroup v2; child cpu user ${shell_times[0]:-?}s system ${shell_times[1]:-?}s"
    fi
  } >&2
  ) || echo "step metrics could not be recorded; the step's exit status is unchanged" >&2
  if [[ -n "$times_file" ]]; then rm -f "$times_file"; fi
fi
exit "$status"
