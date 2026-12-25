#!/usr/bin/env bash
# Deterministic TLA+ SANY & TLC runner for Polyweb formal verification models.
#
# Runs:
#   1. SHA256-verified pinned tla2tools.jar download/cache
#   2. SANY syntax & semantic check on every model and mutant
#   3. Iterative BFS TLC model checking on every faithful model of Polyweb's code:
#      - Captures the shortest counterexample for every violated invariant
#      - Re-checks remaining invariants across 100% of reachable states (with deadlock checking)
#   4. TLC mutation verification on every *Mutant model (must FAIL on its target invariant)
#   5. Structured logs + JSON summary under test_reports/formal-tla/
#
# Pure bash + POSIX tools + Java (no Python/jq required); runs identically in
# eclipse-temurin:21-jre on Woodpecker CI and locally via Docker.
set -euo pipefail

readonly TLA2TOOLS_VERSION="v1.7.4"
readonly TLA2TOOLS_URL="https://github.com/tlaplus/tlaplus/releases/download/${TLA2TOOLS_VERSION}/tla2tools.jar"
readonly TLA2TOOLS_SHA256="936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
CACHE_DIR="${TLA_CACHE_DIR:-${REPO_ROOT}/.tmp/tla-cache}"
META_ROOT="${TLA_META_DIR:-${REPO_ROOT}/.tmp/tla-meta}"
REPORT_DIR="${TLA_REPORT_DIR:-${REPO_ROOT}/test_reports/formal-tla}"
KNOWN_FINDINGS_DIR="${SCRIPT_DIR}/known-findings"
JAR_PATH="${CACHE_DIR}/tla2tools-${TLA2TOOLS_VERSION}.jar"

MODELS=(
  "execution/ExecutionBudgetFailover"
  "execution/StrictDispatchRelease"
  "cache/CacheSingleFlightCoalescing"
  "cache/CacheTelemetryFlushLifecycle"
  "cache/CacheAdminVaultCAS"
  "vault/VaultCAS"
  "cache/CacheMultiStoreLifecycle"
  "oauth/ParallelOAuthLifecycle"
  "resilience/CircuitBreakerRateLimit"
  "updater/ReleaseUpdater"
)

EXTRA_MUTANTS=(
  "oauth/ParallelOAuthThreePollReachabilityMutant"
  "oauth/ParallelOAuthExpiryMutant"
  "execution/ExecutionBudgetFailoverCancelMutant"
  "execution/ExecutionBudgetFailoverCacheMutant"
  "execution/StrictDispatchReleasePurgeMutant"
  "execution/StrictDispatchReleaseWindowMutant"
  "cache/CacheTelemetryFlushUnlockMutant"
  "cache/CacheTelemetryFlushOrphanMutant"
  "vault/VaultCASUnpairedBumpMutant"
)

mkdir -p "${CACHE_DIR}" "${META_ROOT}" "${REPORT_DIR}"

verify_sha256() {
  local file="$1"
  local expected="$2"
  local actual
  actual="$(sha256sum "${file}" | awk '{print $1}')"
  if [[ "${actual}" != "${expected}" ]]; then
    echo "ERROR: SHA256 mismatch for ${file}" >&2
    echo "  expected: ${expected}" >&2
    echo "  actual:   ${actual}" >&2
    return 1
  fi
}

ensure_tla2tools() {
  if [[ -f "${JAR_PATH}" ]]; then
    if verify_sha256 "${JAR_PATH}" "${TLA2TOOLS_SHA256}"; then
      echo "Using cached tla2tools ${TLA2TOOLS_VERSION}: ${JAR_PATH}"
      return 0
    fi
    rm -f "${JAR_PATH}"
  fi
  echo "Downloading tla2tools ${TLA2TOOLS_VERSION} from ${TLA2TOOLS_URL}..."
  curl -fsSL --retry 3 --retry-delay 2 -o "${JAR_PATH}.tmp" "${TLA2TOOLS_URL}"
  verify_sha256 "${JAR_PATH}.tmp" "${TLA2TOOLS_SHA256}"
  mv "${JAR_PATH}.tmp" "${JAR_PATH}"
  echo "Verified tla2tools ${TLA2TOOLS_VERSION} (sha256=${TLA2TOOLS_SHA256})"
}

json_escape() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\t/\\t/g'
}

extract_states_generated() {
  local log="$1"
  awk '/states generated/ { gsub(/,/, "", $1); val = $1 } END { print (val == "" ? 0 : val) }' "${log}"
}

extract_distinct_states() {
  local log="$1"
  awk '/states generated/ { gsub(/,/, "", $4); val = $4 } END { print (val == "" ? 0 : val) }' "${log}"
}

extract_first_violated_invariant() {
  local log="$1"
  awk '/Error: Invariant .* is violated\./ { print $3; exit }' "${log}"
}

array_to_json() {
  local first=1
  printf "["
  for item in "$@"; do
    [[ -z "${item}" ]] && continue
    if [[ ${first} -eq 0 ]]; then
      printf ", "
    fi
    printf '"%s"' "$(json_escape "${item}")"
    first=0
  done
  printf "]"
}

extract_cfg_invariants() {
  local cfg="$1"
  awk '
    /^INVARIANTS/ { in_inv = 1; next }
    /^[A-Z_]+/ { in_inv = 0 }
    in_inv && NF > 0 { print $1 }
  ' "${cfg}"
}

ensure_tla2tools

SANY_FAILURES=0
MODEL_VIOLATIONS=0
KNOWN_FINDINGS=0
UNEXPECTED_VIOLATIONS=0
UNEXPECTED_PASSES=0
MODEL_ERRORS=0
MUTANT_SURVIVED=0
MODEL_JSON_ENTRIES=()
MUTANT_JSON_ENTRIES=()

echo ""
echo "=================================================================="
echo " Polyweb TLA+ Formal Verification (tla2tools ${TLA2TOOLS_VERSION})"
echo "=================================================================="

for model_entry in "${MODELS[@]}"; do
  model_rel_dir="$(dirname "${model_entry}")"
  model="$(basename "${model_entry}")"
  model_dir="${SCRIPT_DIR}/${model_rel_dir}"
  tla_file="${model_dir}/${model}.tla"
  cfg_file="${model_dir}/${model}.cfg"
  mutant="${model}Mutant"
  mutant_tla="${model_dir}/${mutant}.tla"
  mutant_cfg="${model_dir}/${mutant}.cfg"

  # 1. SANY syntax & semantic checks
  for spec in "${model}" "${mutant}"; do
    sany_log="${REPORT_DIR}/sany-${spec}.log"
    echo "[SANY] Checking ${model_rel_dir}/${spec}.tla ..."
    set +e
    (cd "${model_dir}" && java -cp "${JAR_PATH}" tla2sany.SANY "${spec}.tla") > "${sany_log}" 2>&1
    sany_rc=$?
    set -e
    if [[ ${sany_rc} -ne 0 ]] || grep -q "Semantic errors:" "${sany_log}" || grep -q "Parse Error" "${sany_log}"; then
      echo "  FAIL: SANY failed for ${model_rel_dir}/${spec}.tla (rc=${sany_rc})"
      cat "${sany_log}"
      SANY_FAILURES=$((SANY_FAILURES + 1))
    else
      echo "  PASS: SANY clean (${model_rel_dir}/${spec}.tla)"
    fi
  done

  # 2. Iterative BFS TLC check on faithful model of real code
  work_dir="${META_ROOT}/work-${model}"
  rm -rf "${work_dir}"
  mkdir -p "${work_dir}"
  cp "${tla_file}" "${work_dir}/${model}.tla"
  work_cfg="${work_dir}/${model}.cfg"
  cp "${cfg_file}" "${work_cfg}"
  tlc_log="${REPORT_DIR}/tlc-${model}.log"
  violated_list=()
  model_error=0
  final_rc=0
  states_gen=0
  states_distinct=0
  start_ms="$(date +%s%3N)"

  echo "[TLC ] Model checking ${model} (faithful to real code)..."
  while true; do
    meta_dir="${META_ROOT}/${model}"
    rm -rf "${meta_dir}"
    mkdir -p "${meta_dir}"

    set +e
    (
      cd "${work_dir}"
      java -XX:+UseParallelGC -cp "${JAR_PATH}" tlc2.TLC \
        -workers auto \
        -cleanup \
        -metadir "${meta_dir}" \
        -config "${model}.cfg" \
        "${model}.tla"
    ) > "${tlc_log}" 2>&1
    tlc_rc=$?
    set -e
    final_rc=${tlc_rc}

    if [[ ${tlc_rc} -eq 0 ]]; then
      states_gen="$(extract_states_generated "${tlc_log}")"
      states_distinct="$(extract_distinct_states "${tlc_log}")"
      break
    fi

    violated_inv="$(extract_first_violated_invariant "${tlc_log}")"
    if [[ -n "${violated_inv}" ]]; then
      cp "${tlc_log}" "${REPORT_DIR}/tlc-${model}-violation-${violated_inv}.log"
      violated_list+=("${violated_inv}")
      echo "  -> Shortest counterexample found for ${violated_inv} (saved to test_reports/formal-tla/tlc-${model}-violation-${violated_inv}.log)"
      # Remove the violated invariant and re-check remaining invariants across full state space
      awk -v drop="${violated_inv}" '!(NF == 1 && $1 == drop)' "${work_cfg}" > "${work_cfg}.next"
      mv "${work_cfg}.next" "${work_cfg}"
    else
      model_error=1
      states_gen="$(extract_states_generated "${tlc_log}")"
      states_distinct="$(extract_distinct_states "${tlc_log}")"
      echo "  ERROR: ${model} failed with rc=${tlc_rc} (non-invariant failure, e.g. deadlock/eval error)"
      tail -n 30 "${tlc_log}"
      break
    fi
  done

  end_ms="$(date +%s%3N)"
  duration_ms=$((end_ms - start_ms))
  passing_list=()
  while IFS= read -r inv; do
    [[ -n "${inv}" ]] && passing_list+=("${inv}")
  done < <(extract_cfg_invariants "${work_cfg}")

  known_violated_list=()
  unexpected_violated_list=()
  unexpected_pass_list=()
  for inv in "${violated_list[@]}"; do
    [[ -z "${inv}" ]] && continue
    if [[ -f "${KNOWN_FINDINGS_DIR}/${model}.${inv}.txt" ]]; then
      known_violated_list+=("${inv}")
    else
      unexpected_violated_list+=("${inv}")
    fi
  done
  if [[ -d "${KNOWN_FINDINGS_DIR}" && ${model_error} -eq 0 ]]; then
    shopt -s nullglob
    for marker in "${KNOWN_FINDINGS_DIR}/${model}."*.txt; do
      marker_base="$(basename "${marker}" .txt)"
      marker_inv="${marker_base#${model}.}"
      found_violated=0
      for inv in "${violated_list[@]}"; do
        if [[ "${inv}" == "${marker_inv}" ]]; then
          found_violated=1
          break
        fi
      done
      if [[ ${found_violated} -eq 0 ]]; then
        unexpected_pass_list+=("${marker_inv}")
      fi
    done
    shopt -u nullglob
  fi

  if [[ ${#violated_list[@]} -gt 0 ]]; then
    violated_json="$(array_to_json "${violated_list[@]}")"
  else
    violated_json="[]"
  fi
  if [[ ${#known_violated_list[@]} -gt 0 ]]; then
    known_violated_json="$(array_to_json "${known_violated_list[@]}")"
  else
    known_violated_json="[]"
  fi
  if [[ ${#unexpected_violated_list[@]} -gt 0 ]]; then
    unexpected_violated_json="$(array_to_json "${unexpected_violated_list[@]}")"
  else
    unexpected_violated_json="[]"
  fi
  if [[ ${#unexpected_pass_list[@]} -gt 0 ]]; then
    unexpected_pass_json="$(array_to_json "${unexpected_pass_list[@]}")"
  else
    unexpected_pass_json="[]"
  fi
  if [[ ${#passing_list[@]} -gt 0 ]]; then
    passing_json="$(array_to_json "${passing_list[@]}")"
  else
    passing_json="[]"
  fi

  KNOWN_FINDINGS=$((KNOWN_FINDINGS + ${#known_violated_list[@]}))
  UNEXPECTED_VIOLATIONS=$((UNEXPECTED_VIOLATIONS + ${#unexpected_violated_list[@]}))
  UNEXPECTED_PASSES=$((UNEXPECTED_PASSES + ${#unexpected_pass_list[@]}))

  if [[ ${model_error} -ne 0 ]]; then
    model_status="ERROR"
    MODEL_ERRORS=$((MODEL_ERRORS + 1))
  elif [[ ${#unexpected_violated_list[@]} -gt 0 ]]; then
    model_status="VIOLATION"
    MODEL_VIOLATIONS=$((MODEL_VIOLATIONS + 1))
    echo "  FAIL (UNEXPECTED VIOLATION): ${model} violated ${unexpected_violated_json} (known=${known_violated_json}); remaining ${passing_json} PASSED (${states_distinct} distinct / ${states_gen} generated states, ${duration_ms}ms)"
  elif [[ ${#unexpected_pass_list[@]} -gt 0 ]]; then
    model_status="XPASS"
    echo "  FAIL (STALE KNOWN-FINDING MARKER): ${model} now satisfies ${unexpected_pass_json}; delete formal/tla/known-findings/${model}.<Invariant>.txt to lock in the fix (${states_distinct} distinct / ${states_gen} generated states, ${duration_ms}ms)"
  elif [[ ${#known_violated_list[@]} -gt 0 ]]; then
    model_status="KNOWN_FINDING"
    MODEL_VIOLATIONS=$((MODEL_VIOLATIONS + 1))
    echo "  KNOWN FINDING (TRACKED): ${model} violated tracked ${known_violated_json}; remaining ${passing_json} PASSED (${states_distinct} distinct / ${states_gen} generated states, ${duration_ms}ms)"
  else
    model_status="PASS"
    echo "  PASS: ${model} (${states_distinct} distinct / ${states_gen} generated states, ${duration_ms}ms)"
  fi

  MODEL_JSON_ENTRIES+=(
    "$(printf '    {"model": "%s", "status": "%s", "exit_code": %d, "states_generated": %s, "distinct_states": %s, "duration_ms": %d, "violated_invariants": %s, "known_violated_invariants": %s, "unexpected_violated_invariants": %s, "unexpected_passed_invariants": %s, "verified_invariants": %s, "log": "%s"}' \
      "$(json_escape "${model}")" "${model_status}" "${final_rc}" "${states_gen}" "${states_distinct}" "${duration_ms}" "${violated_json}" "${known_violated_json}" "${unexpected_violated_json}" "${unexpected_pass_json}" "${passing_json}" "test_reports/formal-tla/tlc-${model}.log")"
  )

  # 3. TLC mutation check (MUST FAIL with an invariant violation)
  mut_log="${REPORT_DIR}/tlc-${mutant}.log"
  mut_meta="${META_ROOT}/${mutant}"
  rm -rf "${mut_meta}"
  mkdir -p "${mut_meta}"

  echo "[MUT ] Verifying ${mutant} FAILS as expected..."
  m_start_ms="$(date +%s%3N)"
  set +e
  (
    cd "${model_dir}"
    java -XX:+UseParallelGC -cp "${JAR_PATH}" tlc2.TLC \
      -workers auto \
      -cleanup \
      -metadir "${mut_meta}" \
      -config "${mutant_cfg}" \
      "${mutant_tla}"
  ) > "${mut_log}" 2>&1
  mut_rc=$?
  set -e
  m_end_ms="$(date +%s%3N)"
  m_duration_ms=$((m_end_ms - m_start_ms))
  m_states_gen="$(extract_states_generated "${mut_log}")"
  m_states_distinct="$(extract_distinct_states "${mut_log}")"
  m_violated_inv="$(extract_first_violated_invariant "${mut_log}")"

  if [[ ${mut_rc} -ne 0 ]] && [[ -n "${m_violated_inv}" ]]; then
    mut_status="MUTANT_KILLED"
    m_violated_json="[\"${m_violated_inv}\"]"
    echo "  KILLED (EXPECTED): ${mutant} caught by ${m_violated_json} (${m_states_distinct} distinct states, ${m_duration_ms}ms)"
  else
    mut_status="MUTANT_SURVIVED"
    m_violated_json="[]"
    MUTANT_SURVIVED=$((MUTANT_SURVIVED + 1))
    echo "  FAIL: ${mutant} SURVIVED or deadlocked without invariant violation (rc=${mut_rc})!"
    tail -n 30 "${mut_log}"
  fi

  MUTANT_JSON_ENTRIES+=(
    "$(printf '    {"mutant": "%s", "status": "%s", "exit_code": %d, "states_generated": %s, "distinct_states": %s, "duration_ms": %d, "violated_invariants": %s, "log": "%s"}' \
      "$(json_escape "${mutant}")" "${mut_status}" "${mut_rc}" "${m_states_gen}" "${m_states_distinct}" "${m_duration_ms}" "${m_violated_json}" "test_reports/formal-tla/tlc-${mutant}.log")"
  )
done

for mutant_entry in "${EXTRA_MUTANTS[@]}"; do
  mutant_rel_dir="$(dirname "${mutant_entry}")"
  mutant="$(basename "${mutant_entry}")"
  mutant_dir="${SCRIPT_DIR}/${mutant_rel_dir}"
  mutant_tla="${mutant_dir}/${mutant}.tla"
  mutant_cfg="${mutant_dir}/${mutant}.cfg"

  sany_log="${REPORT_DIR}/sany-${mutant}.log"
  echo "[SANY] Checking ${mutant_rel_dir}/${mutant}.tla ..."
  set +e
  (cd "${mutant_dir}" && java -cp "${JAR_PATH}" tla2sany.SANY "${mutant}.tla") > "${sany_log}" 2>&1
  sany_rc=$?
  set -e
  if [[ ${sany_rc} -ne 0 ]] || grep -q "Semantic errors:" "${sany_log}" || grep -q "Parse Error" "${sany_log}"; then
    echo "  FAIL: SANY failed for ${mutant_rel_dir}/${mutant}.tla (rc=${sany_rc})"
    cat "${sany_log}"
    SANY_FAILURES=$((SANY_FAILURES + 1))
  else
    echo "  PASS: SANY clean (${mutant_rel_dir}/${mutant}.tla)"
  fi

  mut_log="${REPORT_DIR}/tlc-${mutant}.log"
  mut_meta="${META_ROOT}/${mutant}"
  rm -rf "${mut_meta}"
  mkdir -p "${mut_meta}"

  echo "[MUT ] Verifying ${mutant} FAILS as expected..."
  m_start_ms="$(date +%s%3N)"
  set +e
  (
    cd "${mutant_dir}"
    java -XX:+UseParallelGC -cp "${JAR_PATH}" tlc2.TLC \
      -workers auto \
      -cleanup \
      -metadir "${mut_meta}" \
      -config "${mutant_cfg}" \
      "${mutant_tla}"
  ) > "${mut_log}" 2>&1
  mut_rc=$?
  set -e
  m_end_ms="$(date +%s%3N)"
  m_duration_ms=$((m_end_ms - m_start_ms))
  m_states_gen="$(extract_states_generated "${mut_log}")"
  m_states_distinct="$(extract_distinct_states "${mut_log}")"
  m_violated_inv="$(extract_first_violated_invariant "${mut_log}")"

  if [[ ${mut_rc} -ne 0 ]] && [[ -n "${m_violated_inv}" ]]; then
    mut_status="MUTANT_KILLED"
    m_violated_json="[\"${m_violated_inv}\"]"
    echo "  KILLED (EXPECTED): ${mutant} caught by ${m_violated_json} (${m_states_distinct} distinct states, ${m_duration_ms}ms)"
  else
    mut_status="MUTANT_SURVIVED"
    m_violated_json="[]"
    MUTANT_SURVIVED=$((MUTANT_SURVIVED + 1))
    echo "  FAIL: ${mutant} SURVIVED or deadlocked without invariant violation (rc=${mut_rc})!"
    tail -n 30 "${mut_log}"
  fi

  MUTANT_JSON_ENTRIES+=(
    "$(printf '    {"mutant": "%s", "status": "%s", "exit_code": %d, "states_generated": %s, "distinct_states": %s, "duration_ms": %d, "violated_invariants": %s, "log": "%s"}' \
      "$(json_escape "${mutant}")" "${mut_status}" "${mut_rc}" "${m_states_gen}" "${m_states_distinct}" "${m_duration_ms}" "${m_violated_json}" "test_reports/formal-tla/tlc-${mutant}.log")"
  )
done

# Write structured JSON summary
summary_path="${REPORT_DIR}/summary.json"
{
  echo "{"
  echo "  \"schema\": \"polyweb.formal-tla-summary/1\","
  echo "  \"tla2tools_version\": \"${TLA2TOOLS_VERSION}\","
  echo "  \"tla2tools_sha256\": \"${TLA2TOOLS_SHA256}\","
  echo "  \"sany_failures\": ${SANY_FAILURES},"
  echo "  \"model_violations\": ${MODEL_VIOLATIONS},"
  echo "  \"known_findings\": ${KNOWN_FINDINGS},"
  echo "  \"unexpected_violations\": ${UNEXPECTED_VIOLATIONS},"
  echo "  \"unexpected_passes\": ${UNEXPECTED_PASSES},"
  echo "  \"model_errors\": ${MODEL_ERRORS},"
  echo "  \"mutants_survived\": ${MUTANT_SURVIVED},"
  echo "  \"models\": ["
  for i in "${!MODEL_JSON_ENTRIES[@]}"; do
    if [[ $((i + 1)) -lt ${#MODEL_JSON_ENTRIES[@]} ]]; then
      echo "${MODEL_JSON_ENTRIES[$i]},"
    else
      echo "${MODEL_JSON_ENTRIES[$i]}"
    fi
  done
  echo "  ],"
  echo "  \"mutants\": ["
  for i in "${!MUTANT_JSON_ENTRIES[@]}"; do
    if [[ $((i + 1)) -lt ${#MUTANT_JSON_ENTRIES[@]} ]]; then
      echo "${MUTANT_JSON_ENTRIES[$i]},"
    else
      echo "${MUTANT_JSON_ENTRIES[$i]}"
    fi
  done
  echo "  ]"
  echo "}"
} > "${summary_path}"

echo ""
echo "=================================================================="
echo " Summary written to: ${summary_path}"
echo "   SANY failures:           ${SANY_FAILURES}"
echo "   Model errors:            ${MODEL_ERRORS}"
echo "   Mutants survived:        ${MUTANT_SURVIVED}"
echo "   Tracked known findings:  ${KNOWN_FINDINGS} (formal/tla/known-findings/*.txt)"
echo "   Unexpected violations:   ${UNEXPECTED_VIOLATIONS}"
echo "   Stale finding markers:   ${UNEXPECTED_PASSES}"
echo "=================================================================="

if [[ ${SANY_FAILURES} -gt 0 || ${MODEL_ERRORS} -gt 0 || ${MUTANT_SURVIVED} -gt 0 ]]; then
  exit 2
fi
if [[ ${UNEXPECTED_VIOLATIONS} -gt 0 || ${UNEXPECTED_PASSES} -gt 0 ]]; then
  exit 1
fi
exit 0
