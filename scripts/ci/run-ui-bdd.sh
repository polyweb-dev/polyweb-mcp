#!/usr/bin/env bash
# Run stubbed and visual UI scenarios against a disposable local API.
set -euo pipefail

REPO_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
TEMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/polyweb-ui-bdd.XXXXXX")
API_PID=
UV_BIN=${UV_BIN:-uv}

cleanup() {
  status=$?
  if [[ -n "$API_PID" ]]; then
    kill "$API_PID" 2>/dev/null || true
    wait "$API_PID" 2>/dev/null || true
  fi
  if [[ $status -ne 0 && -f "$TEMP_DIR/api.log" ]]; then
    echo "--- API log ---"
    cat "$TEMP_DIR/api.log"
    echo "--- End API log ---"
  fi
  rm -rf "$TEMP_DIR"
  exit "$status"
}
trap cleanup EXIT

cd "$REPO_ROOT"
test -f .env || cp .env.example .env
export POLYWEB_DB="$TEMP_DIR/polyweb.db"
export POLYWEB_AUTH_JWT_SECRET="${POLYWEB_AUTH_JWT_SECRET:-ui-bdd-test-secret-material-0123456789abcdef}"
export POLYWEB_ENCRYPTION_KEY="${POLYWEB_ENCRYPTION_KEY:-ui-bdd-encryption-test-material-0123456789}"

"$UV_BIN" run --no-sync polyweb-db upgrade
"$UV_BIN" run --no-sync polyweb-api --host 127.0.0.1 --port 8001 > "$TEMP_DIR/api.log" 2>&1 &
API_PID=$!

api_ready=false
for _ in $(seq 1 30); do
  if curl --fail --silent --show-error http://127.0.0.1:8001/openapi.json > /dev/null; then
    api_ready=true
    break
  fi
  sleep 1
done
if [[ "$api_ready" != true ]]; then
  echo "UI BDD API did not become ready on port 8001." >&2
  exit 1
fi

cd polyweb-ui
pnpm bddgen
"$UV_BIN" run --no-sync python "$REPO_ROOT/scripts/ci/intellici_shard.py" status
# Stubbed scenarios run fully parallel across Playwright workers (see
# playwright.config.ts). The default fills the spot worker but never exceeds
# its cores; PLAYWRIGHT_WORKERS overrides it.
cores=$(nproc)
default_workers=$(( cores < 12 ? cores : 12 ))
export PLAYWRIGHT_WORKERS="${PLAYWRIGHT_WORKERS:-$default_workers}"
echo "Playwright workers: ${PLAYWRIGHT_WORKERS} (nproc ${cores})"
base_grep="${PLAYWRIGHT_GREP:-@stub}"
base_grep_invert="${PLAYWRIGHT_GREP_INVERT:-}"
grep_args=(--grep "$base_grep")
if [[ -n "$base_grep_invert" ]]; then
  grep_args+=(--grep-invert "$base_grep_invert")
fi
parallel_args=("${grep_args[@]}")
serial_args=("${grep_args[@]}")
intellici_serial_args=()
if [[ -n "${SHARD_TESTS_B64:-}${SHARD_TESTS:-}${SHARD_INDEX:-}${SHARD_TOTAL:-}${INTELLICI_QUARANTINE_TESTS_B64:-}${INTELLICI_QUARANTINE_TESTS:-}${INTELLICI_SERIAL_TESTS_B64:-}" ]]; then
  _pw_args() {
    "$UV_BIN" run --no-sync python "$REPO_ROOT/scripts/ci/intellici_shard.py" playwright-args \
      --lane "$1" --base-grep "$base_grep" --base-grep-invert "$base_grep_invert"
  }
  mapfile -t override_parallel < <(_pw_args parallel)
  if (( ${#override_parallel[@]} > 0 )); then parallel_args=("${override_parallel[@]}"); fi
  mapfile -t override_serial < <(_pw_args serial)
  if (( ${#override_serial[@]} > 0 )); then serial_args=("${override_serial[@]}"); fi
  mapfile -t intellici_serial_args < <(_pw_args intellici-serial)
fi
echo "Selected in chromium: $(pnpm exec playwright test --list --project chromium "${parallel_args[@]}" 2>/dev/null | tail -n 1)"
echo "Selected in chromium-serial: $(pnpm exec playwright test --list --project chromium-serial "${serial_args[@]}" 2>/dev/null | tail -n 1)"

# Pass 1: everything except `@serial`, in parallel. An empty selection fails.
# Pass 2: the `@serial` scenarios on one worker, only after pass 1 has
# finished, so their fixed delay windows never compete with other workers.
# The gate selection may hold no `@serial` scenario, so pass 2 may be empty.
# Pass 3 (optional): dynamically classified IntelliCI serial-lane scenarios.
# Each pass also writes a JUnit report for per-scenario durations and status.
status=0
junit_dir="$REPO_ROOT/test_reports/junit"
mkdir -p "$junit_dir"
PLAYWRIGHT_HTML_OUTPUT_DIR=playwright-report \
PLAYWRIGHT_JUNIT_OUTPUT_FILE="$junit_dir/ui-bdd-chromium.xml" \
  pnpm exec playwright test --project chromium "${parallel_args[@]}" \
    --reporter=line --reporter=html --reporter=junit || status=$?
PLAYWRIGHT_HTML_OUTPUT_DIR=playwright-report/serial \
PLAYWRIGHT_JUNIT_OUTPUT_FILE="$junit_dir/ui-bdd-chromium-serial.xml" \
  pnpm exec playwright test --project chromium-serial --workers 1 --pass-with-no-tests \
    "${serial_args[@]}" --reporter=line --reporter=html --reporter=junit || status=$?
if (( ${#intellici_serial_args[@]} > 0 )); then
  PLAYWRIGHT_HTML_OUTPUT_DIR=playwright-report/intellici-serial \
  PLAYWRIGHT_JUNIT_OUTPUT_FILE="$junit_dir/ui-bdd-chromium-intellici-serial.xml" \
    pnpm exec playwright test --project chromium --workers 1 --pass-with-no-tests \
      "${intellici_serial_args[@]}" --reporter=line --reporter=html --reporter=junit || status=$?
fi
exit "$status"
