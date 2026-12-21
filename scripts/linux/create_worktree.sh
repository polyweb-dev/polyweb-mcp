#!/usr/bin/env bash
# ==============================================================================
# Polyweb Generic Worktree Setup Script (Linux/macOS port of
# scripts/windows/create_worktree.bat)
# Usage:
#   create_worktree.sh <branch-name> [mode|folder-name] [mode] [options]
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAIN_REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"

usage() {
    cat <<'EOF'

Usage:
  create_worktree.sh <branch-name> [mode|folder-name] [mode] [options]

Modes:
  docker (or bare, none)    - Fast passthrough: git checkout + .env only (skips uv & pnpm)
  backend (or be)           - Setup backend only (uv sync + polyweb-db upgrade)
  ui (or frontend, fe)      - Setup UI only (pnpm install + bddgen)
  full (or fullstack)       - Setup both backend and UI [default]

Options:
  --base <ref>   Base ref for a NEW branch (default: main; ignored if the branch exists)
  --slot <N>     Worktree slot 1-9; sets .env ports MCP 82N0 / API 82N1 / VITE 5174+N
                 / provider mock 82N2 and allows slot Vite browser origins
  --copy-db      Copy the main checkout's polyweb.db (contains credentials/history).
                 A copy works only if the main database is already at the alpha
                 baseline; otherwise the new worktree refuses it with reset steps.

Examples:
  create_worktree.sh my-feature docker
  create_worktree.sh my-feature backend --base develop
  create_worktree.sh my-feature polyweb_wt_1 backend
  create_worktree.sh my-feature custom-folder-name docker --slot 3
EOF
    exit 1
}

# Map a mode alias to its canonical mode; prints nothing for unknown values.
resolve_mode() {
    case "${1,,}" in
        backend|be) echo backend ;;
        ui|frontend|fe) echo ui ;;
        full|fullstack) echo full ;;
        docker|bare|none) echo docker ;;
    esac
}

if [[ $# -eq 0 || -z "${1:-}" ]]; then
    echo "[ERROR] Missing branch name argument."
    usage
fi

BRANCH="$1"
shift

MODE="full"
FOLDER=""
BASE="main"
BASE_GIVEN=0
SLOT=""
COPY_DB=0
POS=()

while [[ $# -gt 0 ]]; do
    case "${1,,}" in
        --base)
            if [[ -z "${2:-}" ]]; then
                echo "[ERROR] --base requires a git ref (branch, tag, or commit)."
                usage
            fi
            BASE="$2"; BASE_GIVEN=1; shift 2 ;;
        --slot)
            if [[ -z "${2:-}" ]]; then
                echo "[ERROR] --slot requires a worktree slot number 1-9."
                usage
            fi
            SLOT="$2"; shift 2 ;;
        --copy-db)
            COPY_DB=1; shift ;;
        --*)
            echo "[ERROR] Unknown option '$1'."
            usage ;;
        *)
            POS+=("$1"); shift ;;
    esac
done

ARG2="${POS[0]:-}"
ARG3="${POS[1]:-}"

# ARG2 is either a mode or a custom folder name (optionally followed by a mode)
if [[ -n "$ARG2" ]]; then
    m="$(resolve_mode "$ARG2")"
    if [[ -n "$m" ]]; then
        MODE="$m"
    else
        FOLDER="$ARG2"
        m="$(resolve_mode "$ARG3")"
        [[ -n "$m" ]] && MODE="$m"
    fi
fi

if [[ -z "$FOLDER" ]]; then
    # Replace slashes in the branch name for folder safety
    FOLDER="polyweb-${BRANCH//\//-}"
fi

# ------------------------------------------------------------------------------
# Validate --slot: must be a single digit 1-9 (slot 0 is the main checkout)
# ------------------------------------------------------------------------------
if [[ -n "$SLOT" && ! "$SLOT" =~ ^[1-9]$ ]]; then
    echo "[ERROR] Invalid --slot '$SLOT': expected an integer 1-9 (slot 0 is the main checkout)."
    exit 1
fi

# Detect the slot implied by a 'polyweb_wt_N' folder name (N = digit 1-9)
FOLDER_SLOT=""
if [[ "${FOLDER,,}" =~ ^polyweb_wt_([1-9])$ ]]; then
    FOLDER_SLOT="${BASH_REMATCH[1]}"
fi

if [[ -n "$SLOT" ]]; then
    if [[ -n "$FOLDER_SLOT" && "$SLOT" != "$FOLDER_SLOT" ]]; then
        echo "[ERROR] --slot $SLOT conflicts with folder name '$FOLDER' (implies slot $FOLDER_SLOT)."
        exit 1
    fi
elif [[ -n "$FOLDER_SLOT" ]]; then
    SLOT="$FOLDER_SLOT"
    echo "[INFO] Worktree slot $SLOT inferred from folder name '$FOLDER'."
fi

# Run from the repository root so relative paths match the Windows script
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)" || {
    echo "[ERROR] Must be run inside a Git repository."
    exit 1
}
cd "$REPO_ROOT" || exit 1

# ------------------------------------------------------------------------------
# Resolve the branch state and validate --base BEFORE creating anything
# ------------------------------------------------------------------------------
BRANCH_STATE="new"
if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
    BRANCH_STATE="local"
elif git show-ref --verify --quiet "refs/remotes/origin/$BRANCH"; then
    BRANCH_STATE="remote"
fi

if [[ "$BRANCH_STATE" == "new" ]]; then
    if ! git rev-parse --verify --quiet "${BASE}^{commit}" >/dev/null 2>&1; then
        echo "[ERROR] --base ref '$BASE' does not resolve to a commit."
        exit 1
    fi
elif [[ "$BASE_GIVEN" == "1" ]]; then
    echo "[INFO] Branch '$BRANCH' already exists; --base '$BASE' is ignored."
fi

# Set KEY=VALUE in an env file: replace an existing line or append one.
# Preserves a UTF-8 BOM and CRLF line endings if present.
set_env_var() {
    local file="$1" key="$2" value="$3"
    # Escape sed replacement metacharacters; URL values contain slashes.
    local escaped="${value//\\/\\\\}"
    escaped="${escaped//\//\\/}"
    escaped="${escaped//&/\\&}"
    if grep -qE "^(\xEF\xBB\xBF)?${key}=" "$file"; then
        sed -i -E "s/^(\xEF\xBB\xBF)?${key}=[^\r]*/\1${key}=${escaped}/" "$file"
    else
        if [[ -s "$file" && -n "$(tail -c1 "$file")" ]]; then
            printf '\n' >>"$file"
        fi
        printf '%s=%s\n' "$key" "$value" >>"$file"
    fi
}

# Resolve a Python interpreter for safe JSON/CSV .env updates.
resolve_python() {
    if command -v python3 >/dev/null 2>&1; then
        echo python3
    elif command -v python >/dev/null 2>&1; then
        echo python
    else
        return 1
    fi
}

# Ensure POLYWEB_AUTH_BROWSER_ORIGINS in an env file includes both worktree
# Vite loopback origins without duplicating existing origins or corrupting
# JSON-array or comma-separated formats (matching polyweb.configuration.config).
ensure_auth_browser_origins() {
    local file="$1" vite_port="$2" py_bin
    if ! py_bin="$(resolve_python)"; then
        echo "[ERROR] python3 or python is required to update POLYWEB_AUTH_BROWSER_ORIGINS." >&2
        return 1
    fi
    "$py_bin" -I - "$file" "$vite_port" <<'PY'
import json
import re
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
vite_port = sys.argv[2]
targets = [f"http://localhost:{vite_port}", f"http://127.0.0.1:{vite_port}"]

raw_bytes = env_path.read_bytes()
has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
text = raw_bytes[3:].decode("utf-8") if has_bom else raw_bytes.decode("utf-8")
newline = "\r\n" if "\r\n" in text else "\n"

key = "POLYWEB_AUTH_BROWSER_ORIGINS"
pattern = re.compile(rf"^{key}=([^\r\n]*)", re.MULTILINE)
matches = list(pattern.finditer(text))
raw_val = matches[-1].group(1).strip() if matches else ""

quote = ""
sq_match = re.match(r"^'([^']*)'(?:\s+#.*)?$", raw_val)
dq_match = re.match(r'^"((?:\\.|[^"\\])*)"(?:\s+#.*)?$', raw_val)
if sq_match:
    quote = "'"
    inner = sq_match.group(1).strip()
elif dq_match:
    quote = '"'
    inner = re.sub(r'\\(["\\])', r"\1", dq_match.group(1)).strip()
else:
    inner = re.sub(r"\s+#.*$", "", raw_val).strip()

if not inner:
    fmt = "json"
    if quote == '"':
        quote = ""
    origins = []
elif inner.startswith("["):
    fmt = "json"
    parsed = json.loads(inner)
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError(f"{key} JSON value must be a list of strings")
    origins = [item.strip() for item in parsed if item.strip()]
else:
    fmt = "csv"
    origins = [item.strip() for item in inner.split(",") if item.strip()]

seen = {origin.rstrip("/").lower() for origin in origins}
for target in targets:
    if target.lower() not in seen:
        origins.append(target)
        seen.add(target.lower())

if fmt == "json":
    serialized = json.dumps(origins)
    if quote == "'":
        rendered = f"'{serialized}'"
    elif quote == '"':
        escaped = serialized.replace("\\", "\\\\").replace('"', '\\"')
        rendered = f'"{escaped}"'
    else:
        rendered = serialized
else:
    serialized = ",".join(origins)
    rendered = f"{quote}{serialized}{quote}" if quote else serialized

replacement_line = f"{key}={rendered}"
if matches:
    last = matches[-1]
    text = text[: last.start()] + replacement_line + text[last.end() :]
else:
    if text and not text.endswith("\n"):
        text += newline
    text += replacement_line + newline

out_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + text.encode("utf-8")
env_path.write_bytes(out_bytes)
PY
}

TARGET_PATH="../$FOLDER"
BASE_USED="$BASE"
PORTS_USED="unchanged"
DB_USED="fresh"

echo
echo "-------------------------------------------------------"
echo "Setting up worktree: $BRANCH"
echo "Path: $TARGET_PATH"
echo "Target mode: [$MODE]"
echo "-------------------------------------------------------"

# 1. Create Git Worktree (checks local, then remote, else creates new from --base)
if [[ "$BRANCH_STATE" == "local" ]]; then
    BASE_USED="existing branch"
    echo "[1/6] Checking out existing local branch '$BRANCH' in worktree '$TARGET_PATH'..."
    git worktree add "$TARGET_PATH" "$BRANCH"
elif [[ "$BRANCH_STATE" == "remote" ]]; then
    BASE_USED="existing branch"
    echo "[1/6] Checking out remote branch 'origin/$BRANCH' in worktree '$TARGET_PATH'..."
    git worktree add --track -b "$BRANCH" "$TARGET_PATH" "origin/$BRANCH"
else
    echo "[1/6] Branch not found locally or remotely. Creating new branch '$BRANCH' from '$BASE'..."
    git worktree add -b "$BRANCH" "$TARGET_PATH" "$BASE"
fi
if [[ $? -ne 0 ]]; then
    echo "[ERROR] Failed to create git worktree for '$BRANCH'."
    exit 1
fi

# 2. Copy .env, assign slot ports, and optionally copy the database
if [[ -f ".env" ]]; then
    echo "[2/6] Copying root .env file to '$TARGET_PATH/.env'..."
    cp -f ".env" "$TARGET_PATH/.env"
    if [[ -n "$SLOT" ]]; then
        MCP_PORT=$((8200 + SLOT * 10))
        API_PORT=$((8200 + SLOT * 10 + 1))
        VITE_PORT=$((5174 + SLOT))
        MOCK_PORT=$((8200 + SLOT * 10 + 2))
        echo "[2/6] Assigning slot $SLOT ports: POLYWEB_MCP_PORT=$MCP_PORT, POLYWEB_API_PORT=$API_PORT, VITE_PORT=$VITE_PORT, POLYWEB_PROVIDER_MOCK_PORT=$MOCK_PORT"
        if ! { set_env_var "$TARGET_PATH/.env" POLYWEB_MCP_PORT "$MCP_PORT" &&
               set_env_var "$TARGET_PATH/.env" POLYWEB_API_PORT "$API_PORT" &&
               set_env_var "$TARGET_PATH/.env" VITE_PORT "$VITE_PORT" &&
               set_env_var "$TARGET_PATH/.env" POLYWEB_PROVIDER_MOCK_PORT "$MOCK_PORT"; }; then
            echo "[ERROR] Failed to write worktree ports into '$TARGET_PATH/.env'."
            exit 1
        fi
        # A copied mock origin points at the main checkout's mock; move it to this slot.
        if grep -qE "^(\xEF\xBB\xBF)?POLYWEB_PROVIDER_MOCK_URL=." "$TARGET_PATH/.env" &&
           ! set_env_var "$TARGET_PATH/.env" POLYWEB_PROVIDER_MOCK_URL "http://127.0.0.1:$MOCK_PORT"; then
            echo "[ERROR] Failed to write the provider mock origin into '$TARGET_PATH/.env'."
            exit 1
        fi
        # Allow the worktree's Vite origins for browser auth refresh cookies.
        if ! ensure_auth_browser_origins "$TARGET_PATH/.env" "$VITE_PORT"; then
            echo "[ERROR] Failed to update POLYWEB_AUTH_BROWSER_ORIGINS in '$TARGET_PATH/.env'."
            exit 1
        fi
        PORTS_USED="MCP=$MCP_PORT, API=$API_PORT, VITE=$VITE_PORT, MOCK=$MOCK_PORT"
    else
        echo "[WARNING] No slot resolved for folder '$FOLDER': .env ports were copied"
        echo "          unchanged from the main checkout and will collide if both run at once."
        echo "          Re-run with '--slot N' or use a 'polyweb_wt_N' folder name."
    fi
else
    echo "[2/6] Warning: No .env file found in root repository. Skipping copy."
    echo "[WARNING] No .env in the main checkout - worktree ports cannot be assigned."
fi

if [[ "$COPY_DB" == "1" ]]; then
    if [[ -f "polyweb.db" ]]; then
        echo "[2/6] Copying polyweb.db to '$TARGET_PATH/polyweb.db'..."
        cp -f "polyweb.db" "$TARGET_PATH/polyweb.db"
        DB_USED="copied"
        echo "[WARNING] The copied polyweb.db contains stored provider credentials"
        echo "          and real request history - treat it as sensitive."
        echo "[INFO] The copy opens only if it is at the alpha baseline revision;"
        echo "       an older database is refused with reset instructions."
    else
        echo "[2/6] [INFO] --copy-db given but no polyweb.db found in main checkout. Skipping copy."
    fi
else
    echo "[2/6] [INFO] polyweb.db is NOT copied - use --copy-db to opt in;"
    echo "          a fresh database will be created by 'polyweb-db upgrade'."
fi

# 3. Backend Setup (uv sync + database migration)
if [[ "$MODE" == "ui" || "$MODE" == "docker" ]]; then
    echo "[3/6] [SKIP] Mode is '$MODE' - skipping backend 'uv sync'."
else
    echo "[3/6] Initializing backend virtualenv with 'uv sync' in '$TARGET_PATH'..."
    if ! (cd "$TARGET_PATH" && uv sync); then
        echo "[ERROR] 'uv sync' failed in '$TARGET_PATH'."
        exit 1
    fi
    echo "[3/6] Ensuring database schema is current with 'uv run polyweb-db upgrade'..."
    if ! (cd "$TARGET_PATH" && uv run polyweb-db upgrade); then
        echo "[WARNING] Database upgrade reported an issue in '$TARGET_PATH'."
    fi
fi

# 4. UI Setup (pnpm install + bddgen)
UI_ENV_LOCAL="$MAIN_REPO/polyweb-ui/.env.local"
if [[ "$MODE" == "backend" ]]; then
    echo "[4/6] [SKIP] Mode is 'backend' - skipping UI dependency setup."
elif [[ "$MODE" == "docker" ]]; then
    echo "[4/6] [SKIP] Mode is 'docker' - skipping UI dependencies."
    if [[ -d "$TARGET_PATH/polyweb-ui" && -f "$UI_ENV_LOCAL" ]]; then
        echo "[4/6] Copying UI .env.local to '$TARGET_PATH/polyweb-ui/.env.local'..."
        cp -f "$UI_ENV_LOCAL" "$TARGET_PATH/polyweb-ui/.env.local"
    fi
else
    if [[ -f "$TARGET_PATH/polyweb-ui/package.json" ]]; then
        echo "[4/6] Setting up UI dependencies in '$TARGET_PATH/polyweb-ui'..."
        [[ -f "$UI_ENV_LOCAL" ]] && cp -f "$UI_ENV_LOCAL" "$TARGET_PATH/polyweb-ui/.env.local"
        if ! (cd "$TARGET_PATH/polyweb-ui" && pnpm install --store-dir "$MAIN_REPO/.pnpm-store"); then
            echo "[ERROR] 'pnpm install' failed in '$TARGET_PATH/polyweb-ui'."
            exit 1
        fi
        echo "[4/6] Generating Playwright BDD specs with 'pnpm bddgen'..."
        (cd "$TARGET_PATH/polyweb-ui" && pnpm bddgen)
    else
        echo "[4/6] [INFO] No polyweb-ui directory found on this branch. Skipping UI setup."
    fi
fi

# 5. CodeGraph Initialization
if command -v codegraph >/dev/null 2>&1; then
    echo "[5/6] Initializing CodeGraph index in '$TARGET_PATH' with 'codegraph init -y'..."
    (cd "$TARGET_PATH" && codegraph init -y)
else
    echo "[5/6] [SKIP] 'codegraph' CLI not found. Skipping CodeGraph initialization."
fi

echo
echo "-------------------------------------------------------"
echo "[OK] Worktree setup complete."
echo "  Branch : $BRANCH"
echo "  Base   : $BASE_USED"
echo "  Path   : $TARGET_PATH"
echo "  Mode   : $MODE"
echo "  Slot   : ${SLOT:-none}"
echo "  Ports  : $PORTS_USED"
echo "  DB     : $DB_USED"
echo "-------------------------------------------------------"
exit 0
