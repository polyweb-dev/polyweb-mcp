#!/usr/bin/env bash
# Parallel check runner sourced by Woodpecker workflows under `set -euo pipefail`.
failed=""
_p_pids=()
_p_names=()
_p_outs=()

check() {
  local name=$1 out=$2 status
  shift 2
  echo "== $name: $*"
  set +e
  "$@" 2>&1 | tee "$out"
  status=${PIPESTATUS[0]}
  set -e
  if [ "$status" -ne 0 ]; then
    failed="$failed $name"
    echo "== $name failed (exit status $status); output in $out"
  fi
}

check_bg() {
  local name=$1 out=$2
  shift 2
  "$@" > "$out" 2>&1 &
  _p_pids+=("$!")
  _p_names+=("$name")
  _p_outs+=("$out")
}

wait_checks() {
  local i status name out
  for i in "${!_p_pids[@]}"; do
    name=${_p_names[$i]}
    out=${_p_outs[$i]}
    set +e
    wait "${_p_pids[$i]}"
    status=$?
    set -e
    echo "== $name"
    if [ "$out" != "/dev/null" ] && [ -f "$out" ]; then
      cat "$out"
    fi
    if [ "$status" -ne 0 ]; then
      failed="$failed $name"
      echo "== $name failed (exit status $status); output in $out"
    fi
  done
  _p_pids=()
  _p_names=()
  _p_outs=()
}
