#!/usr/bin/env bash
# ==============================================================================
# Polyweb Post-Merge Worktree & Branch Cleanup
#
# Safely removes clean managed git worktrees (~/.t3/worktrees/polyweb-mcp/* or
# sibling polyweb_wt_*) whose HEAD is an ancestor of origin/main, tears down
# their running -dev / -npd Docker Compose projects by name, deletes merged
# local branches (skipping main/master and branches still checked out), and
# runs `git worktree prune` + `git fetch --prune origin`.
#
# Usage:
#   cleanup_merged_worktrees.sh [--dry-run] [--repo <path>]
# ==============================================================================
set -euo pipefail

DRY_RUN=0
REPO_ARG=""

usage() {
    cat <<'EOF'
Usage:
  cleanup_merged_worktrees.sh [--dry-run] [--repo <path>]

Options:
  -n, --dry-run       Preview worktrees, Docker projects, and branches that would be removed.
  --repo <path>       Path inside the target git repository or worktree (default: current git common root).
  -h, --help          Show this help message.
EOF
}

die() {
    echo "[ERROR] $*" >&2
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -n|--dry-run)
            DRY_RUN=1
            shift
            ;;
        --repo)
            [[ $# -ge 2 ]] || die "--repo requires a path argument."
            REPO_ARG="$2"
            shift 2
            ;;
        --repo=*)
            REPO_ARG="${1#--repo=}"
            [[ -n "$REPO_ARG" ]] || die "--repo requires a non-empty path."
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown argument: $1 (use --help for usage)"
            ;;
    esac
done

START_DIR="${REPO_ARG:-$PWD}"
[[ -d "$START_DIR" ]] || die "Repository path does not exist: $START_DIR"

COMMON_DIR="$(git -C "$START_DIR" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
if [[ -z "$COMMON_DIR" ]]; then
    die "Not a git repository: $START_DIR"
fi

if [[ "$(basename "$COMMON_DIR")" == ".git" ]]; then
    MAIN_ROOT="$(cd "$(dirname "$COMMON_DIR")" && pwd -P)"
else
    MAIN_ROOT="$(cd "$COMMON_DIR" && pwd -P)"
fi

CALLER_ROOT=""
if caller_top="$(git rev-parse --show-toplevel 2>/dev/null)"; then
    CALLER_ROOT="$(cd "$caller_top" && pwd -P)"
fi

if [[ "$DRY_RUN" == "0" ]] && git -C "$MAIN_ROOT" remote get-url origin >/dev/null 2>&1; then
    if git -C "$MAIN_ROOT" fetch --prune origin >/dev/null 2>&1; then
        echo "[FETCHED] git fetch --prune origin"
    else
        echo "[WARN]    git fetch --prune origin failed; continuing with local origin/main." >&2
    fi
fi

TARGET_REF="origin/main"
if ! TARGET_SHA="$(git -C "$MAIN_ROOT" rev-parse --verify --quiet "refs/remotes/$TARGET_REF")"; then
    die "Missing remote ref '$TARGET_REF' in $MAIN_ROOT. Run 'git fetch origin' first."
fi

MAIN_PARENT="$(dirname "$MAIN_ROOT")"
REPO_NAME="$(basename "$MAIN_ROOT")"
T3_POLYWEB_DIR="${HOME}/.t3/worktrees/polyweb-mcp"
T3_REPO_DIR="${HOME}/.t3/worktrees/${REPO_NAME}"

DOCKER_READY=0
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    DOCKER_READY=1
fi

is_managed_worktree() {
    local wt="$1"
    local wt_parent wt_name
    wt_parent="$(dirname "$wt")"
    wt_name="$(basename "$wt")"

    if [[ "$wt" == "$T3_POLYWEB_DIR"/* || "$wt" == "$T3_REPO_DIR"/* ]]; then
        return 0
    fi
    if [[ "$wt_parent" == "$MAIN_PARENT" && "$wt_name" == polyweb_wt_* ]]; then
        return 0
    fi
    return 1
}

docker_project_exists() {
    local project="$1"
    [[ "$DOCKER_READY" == "1" ]] || return 1
    if [[ -n "$(docker ps -a --filter "label=com.docker.compose.project=${project}" -q 2>/dev/null)" ]]; then
        return 0
    fi
    if [[ -n "$(docker network ls --filter "label=com.docker.compose.project=${project}" -q 2>/dev/null)" ]]; then
        return 0
    fi
    return 1
}

teardown_worktree_docker() {
    local wt_path="$1"
    [[ "$DOCKER_READY" == "1" ]] || return 0

    local folder base project
    folder="$(basename "$wt_path")"
    if [[ "${folder,,}" =~ ^polyweb_wt_([1-9][0-9]*)$ ]]; then
        base="polyweb-wt${BASH_REMATCH[1]}"
    else
        base="$(printf '%s' "${folder,,}" | tr '_' '-' | tr -cd 'a-z0-9-')"
    fi

    # Never touch the production 'polyweb' compose project.
    if [[ ! "$base" =~ ^[a-z0-9][a-z0-9-]*$ || "$base" == "polyweb" ]]; then
        return 0
    fi

    for project in "${base}-dev" "${base}-npd"; do
        if docker_project_exists "$project"; then
            if [[ "$DRY_RUN" == "1" ]]; then
                echo "[DRY-RUN] Tear down Docker Compose project: $project"
            else
                echo "[DOCKER] Tearing down Compose project: $project"
                (cd / && docker compose -p "$project" down --volumes --remove-orphans >/dev/null 2>&1) || true
            fi
            DOCKER_TORN_DOWN=$((DOCKER_TORN_DOWN + 1))
        fi
    done
}

WT_REMOVED=0
WT_SKIPPED=0
DOCKER_TORN_DOWN=0
BRANCH_DELETED=0
BRANCH_SKIPPED=0

declare -A SURVIVING_BRANCHES=()

record_surviving_branch() {
    local branch="$1"
    if [[ -n "$branch" && "$branch" != "detached" ]]; then
        SURVIVING_BRANCHES["$branch"]=1
    fi
}

skip_worktree() {
    local wt="$1" branch="$2" reason="$3" keep_branch="${4:-1}"
    echo "[SKIP]    Worktree $wt (${branch:-detached}) — $reason"
    [[ "$keep_branch" == "1" ]] && record_surviving_branch "$branch"
    WT_SKIPPED=$((WT_SKIPPED + 1))
}

process_worktree() {
    local wt_path="$1" wt_head="$2" wt_branch="$3" wt_locked="$4" wt_bare="$5" wt_prunable="$6"
    [[ -n "$wt_path" ]] || return 0

    local canon_wt="$wt_path"
    [[ -d "$wt_path" ]] && canon_wt="$(cd "$wt_path" && pwd -P)"

    local display_branch="${wt_branch:-detached}"
    local short_head="${wt_head:0:8}"

    if [[ "$canon_wt" == "$MAIN_ROOT" ]]; then
        skip_worktree "$canon_wt" "$wt_branch" "main checkout"; return 0
    elif [[ -n "$CALLER_ROOT" && "$canon_wt" == "$CALLER_ROOT" ]]; then
        skip_worktree "$canon_wt" "$wt_branch" "active shell worktree"; return 0
    elif [[ "$wt_bare" == "1" ]]; then
        skip_worktree "$canon_wt" "" "bare repository" 0; return 0
    elif ! is_managed_worktree "$canon_wt"; then
        skip_worktree "$canon_wt" "$wt_branch" "outside managed paths"; return 0
    elif [[ "$wt_locked" == "1" ]]; then
        skip_worktree "$canon_wt" "$wt_branch" "locked"; return 0
    elif [[ "$wt_prunable" == "1" || ! -d "$canon_wt" ]]; then
        skip_worktree "$canon_wt" "$wt_branch" "missing directory (will be pruned)" 0; return 0
    elif [[ "$wt_branch" == "main" || "$wt_branch" == "master" ]]; then
        skip_worktree "$canon_wt" "$wt_branch" "protected branch"; return 0
    fi

    local status_out
    if ! status_out="$(git -C "$canon_wt" status --porcelain 2>/dev/null)"; then
        skip_worktree "$canon_wt" "$wt_branch" "unable to inspect git status"; return 0
    elif [[ -n "$status_out" ]]; then
        skip_worktree "$canon_wt" "$wt_branch" "uncommitted/untracked changes"; return 0
    fi

    if [[ -z "$wt_head" ]] || ! git -C "$MAIN_ROOT" merge-base --is-ancestor "$wt_head" "$TARGET_REF" 2>/dev/null; then
        skip_worktree "$canon_wt" "$display_branch @ ${short_head:-unknown}" "unmerged commits" 0
        record_surviving_branch "$wt_branch"
        return 0
    fi

    teardown_worktree_docker "$canon_wt"

    if [[ "$DRY_RUN" == "1" ]]; then
        echo "[DRY-RUN] Remove worktree: $canon_wt ($display_branch @ $short_head)"
        WT_REMOVED=$((WT_REMOVED + 1))
    else
        if git -C "$MAIN_ROOT" worktree remove "$canon_wt" >/dev/null 2>&1; then
            echo "[REMOVED] Worktree: $canon_wt ($display_branch @ $short_head)"
            WT_REMOVED=$((WT_REMOVED + 1))
        else
            echo "[SKIP]    Worktree $canon_wt ($display_branch) — git worktree remove failed"
            record_surviving_branch "$wt_branch"
            WT_SKIPPED=$((WT_SKIPPED + 1))
        fi
    fi
}

echo "=== Polyweb Merged Worktree Cleanup ==="
echo "Repo:   $MAIN_ROOT"
echo "Target: $TARGET_REF (${TARGET_SHA:0:8})"
if [[ "$DRY_RUN" == "1" ]]; then
    echo "Mode:   DRY-RUN (no changes will be made)"
else
    echo "Mode:   APPLY"
fi
echo

# 1. Inspect and remove clean merged managed worktrees.
curr_wt=""
curr_head=""
curr_branch=""
curr_locked=0
curr_bare=0
curr_prunable=0

while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ -z "$line" ]]; then
        process_worktree "$curr_wt" "$curr_head" "$curr_branch" "$curr_locked" "$curr_bare" "$curr_prunable"
        curr_wt=""
        curr_head=""
        curr_branch=""
        curr_locked=0
        curr_bare=0
        curr_prunable=0
        continue
    fi
    case "$line" in
        "worktree "*)
            curr_wt="${line#worktree }"
            ;;
        "HEAD "*)
            curr_head="${line#HEAD }"
            ;;
        "branch refs/heads/"*)
            curr_branch="${line#branch refs/heads/}"
            ;;
        "detached")
            curr_branch="detached"
            ;;
        "locked"*)
            curr_locked=1
            ;;
        "bare")
            curr_bare=1
            ;;
        "prunable"*)
            curr_prunable=1
            ;;
    esac
done < <(git -C "$MAIN_ROOT" worktree list --porcelain; printf '\n')

# In apply mode, refresh surviving checked-out branches from git directly.
if [[ "$DRY_RUN" == "0" ]]; then
    SURVIVING_BRANCHES=()
    while IFS= read -r line; do
        if [[ "$line" == "branch refs/heads/"* ]]; then
            record_surviving_branch "${line#branch refs/heads/}"
        fi
    done < <(git -C "$MAIN_ROOT" worktree list --porcelain)
fi

echo
# 2. Delete merged local branches (skipping main/master and branches still checked out).
while IFS= read -r branch; do
    [[ -n "$branch" ]] || continue
    if [[ "$branch" == "main" || "$branch" == "master" ]]; then
        echo "[SKIP]    Branch $branch — protected branch"
        BRANCH_SKIPPED=$((BRANCH_SKIPPED + 1))
        continue
    fi
    if [[ -n "${SURVIVING_BRANCHES[$branch]+x}" ]]; then
        echo "[SKIP]    Branch $branch — checked out in surviving worktree"
        BRANCH_SKIPPED=$((BRANCH_SKIPPED + 1))
        continue
    fi

    if [[ "$DRY_RUN" == "1" ]]; then
        echo "[DRY-RUN] Delete merged branch: $branch"
        BRANCH_DELETED=$((BRANCH_DELETED + 1))
    else
        if git -C "$MAIN_ROOT" branch -d "$branch" >/dev/null 2>&1; then
            echo "[DELETED] Branch: $branch"
            BRANCH_DELETED=$((BRANCH_DELETED + 1))
        else
            echo "[SKIP]    Branch $branch — git branch -d failed"
            BRANCH_SKIPPED=$((BRANCH_SKIPPED + 1))
        fi
    fi
done < <(git -C "$MAIN_ROOT" branch --merged "$TARGET_REF" --format='%(refname:short)')

echo
# 3. Prune stale worktree metadata (and note fetch in dry-run).
if [[ "$DRY_RUN" == "1" ]]; then
    echo "[DRY-RUN] Would run: git fetch --prune origin"
    echo "[DRY-RUN] Would run: git worktree prune"
else
    git -C "$MAIN_ROOT" worktree prune
    echo "[PRUNED]  git worktree prune"
fi

echo
echo "=== Summary ==="
if [[ "$DRY_RUN" == "1" ]]; then
    echo "Worktrees:       would remove=$WT_REMOVED, skipped=$WT_SKIPPED"
    echo "Docker projects: would tear down=$DOCKER_TORN_DOWN"
    echo "Local branches:  would delete=$BRANCH_DELETED, skipped=$BRANCH_SKIPPED"
else
    echo "Worktrees:       removed=$WT_REMOVED, skipped=$WT_SKIPPED"
    echo "Docker projects: torn down=$DOCKER_TORN_DOWN"
    echo "Local branches:  deleted=$BRANCH_DELETED, skipped=$BRANCH_SKIPPED"
fi
