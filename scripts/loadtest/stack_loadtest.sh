#!/usr/bin/env bash
# ==============================================================================
# Resource-constrained rootless Docker stack wrapper for load testing.
#
# Always uses this worktree's `-dev` Compose project and ports from `.env`,
# enforces rootless Docker, applies CPU/memory cgroup limits to `api`/`mcp`,
# and verifies the active cgroup limits inside the running container.
#
# Usage:
#   scripts/loadtest/stack_loadtest.sh up [--cpus 2.0] [--memory 4g] [--prod-image] [--fresh]
#   scripts/loadtest/stack_loadtest.sh down [-v]
#   scripts/loadtest/stack_loadtest.sh verify-limits
#   scripts/loadtest/stack_loadtest.sh stats
#   scripts/loadtest/stack_loadtest.sh ps
#   scripts/loadtest/stack_loadtest.sh logs [service...]
#   scripts/loadtest/stack_loadtest.sh exec-api <cmd...>
#   scripts/loadtest/stack_loadtest.sh exec-mock <cmd...>
# ==============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

die() {
    echo "[ERROR] $*" >&2
    exit 1
}

[[ -f .env ]] || die "No .env in $REPO_ROOT."

# Verify rootless Docker daemon.
SECURITY_OPTS="$(docker info --format '{{.SecurityOptions}}' 2>/dev/null || true)"
[[ "$SECURITY_OPTS" == *rootless* ]] || die "Docker daemon is not rootless ($SECURITY_OPTS)."

env_value() {
    local name="$1"
    if [[ -n "${!name:-}" ]]; then
        printf '%s' "${!name}"
        return
    fi
    grep -E "^(\xEF\xBB\xBF)?${name}=" .env | tail -n 1 | cut -d= -f2- | tr -d "\r\"'" || true
}

FOLDER="$(basename "$REPO_ROOT")"
if [[ "${FOLDER,,}" =~ ^polyweb_wt_([1-9])$ ]]; then
    DEFAULT_PROJECT="polyweb-wt${BASH_REMATCH[1]}-dev"
else
    DEFAULT_PROJECT="$(printf '%s' "${FOLDER,,}" | tr '_' '-' | tr -cd 'a-z0-9-')-dev"
fi
PROJECT="${POLYWEB_STACK_PROJECT:-$DEFAULT_PROJECT}"
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9-]*-dev$ ]] ||
    die "Compose project '$PROJECT' must end in -dev; refusing to touch pd."

for name in POLYWEB_API_PORT POLYWEB_MCP_PORT POLYWEB_PROVIDER_MOCK_PORT; do
    port="$(env_value "$name")"
    [[ "$port" =~ ^[0-9]+$ ]] || die "$name is not set in .env."
    case "$port" in
        3000 | 3100 | 8000 | 8001 | 8080 | 8090 | 8100 | 8101 | 9000 | 9090)
            die "$name=$port belongs to another service on this host; use the worktree port." ;;
    esac
    export "$name=$port"
done
export POLYWEB_STACK_PROJECT="$PROJECT"

COMMAND="${1:-}"
[[ -n "$COMMAND" ]] || die "Missing command (up|down|verify-limits|stats|ps|logs|exec-api|exec-mock)."
shift

PROD_IMAGE=0
FRESH=0
EXTRA_ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --cpus)
            export POLYWEB_LOADTEST_API_CPUS="$2"
            shift 2
            ;;
        --memory)
            export POLYWEB_LOADTEST_API_MEMORY="$2"
            shift 2
            ;;
        --mcp-cpus)
            export POLYWEB_LOADTEST_MCP_CPUS="$2"
            shift 2
            ;;
        --mcp-memory)
            export POLYWEB_LOADTEST_MCP_MEMORY="$2"
            shift 2
            ;;
        --prod-image)
            PROD_IMAGE=1
            shift
            ;;
        --fresh)
            FRESH=1
            shift
            ;;
        *)
            EXTRA_ARGS+=("$1")
            shift
            ;;
    esac
done

COMPOSE_FILES=(
    -f compose.yaml
    -f docker/npd/compose.yaml
    -f docker/dev/compose.yaml
    -f docker/loadtest/compose.yaml
)
if [[ "$PROD_IMAGE" -eq 1 ]]; then
    COMPOSE_FILES+=(-f docker/loadtest/compose.prod.yaml)
fi

compose() {
    docker compose -p "$PROJECT" "${COMPOSE_FILES[@]}" "$@"
}

verify_limits() {
    echo "=== Rootless Docker cgroup limits (project=$PROJECT) ==="
    for svc in api mcp; do
        cid="$(compose ps -q "$svc" || true)"
        [[ -n "$cid" ]] || continue
        cpu_max="$(docker exec "$cid" cat /sys/fs/cgroup/cpu.max 2>/dev/null || echo unavailable)"
        mem_max="$(docker exec "$cid" cat /sys/fs/cgroup/memory.max 2>/dev/null || echo unavailable)"
        inspect="$(docker inspect --format 'NanoCpus={{.HostConfig.NanoCpus}} Memory={{.HostConfig.Memory}}' "$cid")"
        echo "  $svc ($cid): $inspect | cgroup cpu.max=[$cpu_max] memory.max=[$mem_max]"
    done
}

MOCK_DB=/data/polyweb.mock-dev.db
SEED_COMMAND="test -e $MOCK_DB && echo 'Polyweb mock dev DB exists; seed skipped.' || \
uv run --no-sync python scripts/seed_dev.py --database $MOCK_DB \
--keys-from-mock http://provider-mock:8212"

case "$COMMAND" in
    up)
        if [[ "$FRESH" -eq 1 ]]; then
            compose down -v --remove-orphans || true
        fi
        echo "[INFO] Rootless Docker loadtest stack $PROJECT: api=${POLYWEB_LOADTEST_API_CPUS:-2.0}c/${POLYWEB_LOADTEST_API_MEMORY:-4g} (prod_image=$PROD_IMAGE)"
        compose build provider-mock api
        compose up -d --wait provider-mock
        compose run --rm --no-deps api sh -c "$SEED_COMMAND"
        compose up -d --wait api mcp
        verify_limits
        echo "[OK] API=http://127.0.0.1:$POLYWEB_API_PORT MCP=http://127.0.0.1:$POLYWEB_MCP_PORT/mcp MOCK=http://127.0.0.1:$POLYWEB_PROVIDER_MOCK_PORT"
        ;;
    down)
        compose down "${EXTRA_ARGS[@]}"
        ;;
    restart)
        compose restart "${EXTRA_ARGS[@]}"
        compose up -d --no-recreate --wait api mcp
        ;;
    verify-limits)
        verify_limits
        ;;
    stats)
        cids="$(compose ps -q)"
        [[ -n "$cids" ]] || die "No running containers for $PROJECT."
        # shellcheck disable=SC2086
        docker stats --no-stream $cids
        ;;
    ps)
        compose ps "${EXTRA_ARGS[@]}"
        ;;
    logs)
        compose logs "${EXTRA_ARGS[@]}"
        ;;
    exec-api)
        compose exec -T api "${EXTRA_ARGS[@]}"
        ;;
    exec-mock)
        compose exec -T provider-mock "${EXTRA_ARGS[@]}"
        ;;
    *)
        die "Unknown command: $COMMAND"
        ;;
esac
