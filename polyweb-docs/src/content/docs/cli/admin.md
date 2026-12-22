---
title: Admin CLI (polyweb-admin)
description: Manage projects, members, API keys, vault credentials, pools, providers, limits, settings, caching, traces, usage, retention, and updates over the Polyweb API.
---

The `polyweb-admin` CLI is Polyweb's control-plane command-line client. Every command calls the Polyweb REST API over HTTP/HTTPS—it never opens the SQLite database directly.

To bootstrap the first `system_admin` account directly against the database, use [`polyweb-users`](/setup/admin-accounts/). For data-plane `search` and `fetch`, use [`polyweb`](/cli/search-and-fetch/).

## Authentication (human session only)

`polyweb-admin` accepts **human account sessions only**:

1. `POLYWEB_ADMIN_TOKEN` environment variable (a human JWT access token)
2. Stored profile session saved by `polyweb-admin auth login` (automatically refreshed with a cross-process file lock)

Project API keys (`fs_live_*`) are never used for admin operations: `POLYWEB_API_KEY` and profile `api_key` values are ignored, and passing an `fs_live_*` token in `POLYWEB_ADMIN_TOKEN` is rejected with exit code `3`.

```bash
# Interactive masked password prompt
uv run polyweb-admin auth login \
  --api-url http://127.0.0.1:8001 \
  --email admin@example.com \
  --activate

# Non-interactive login via stdin or named environment variable
printf '%s' "$ADMIN_PASSWORD" | uv run polyweb-admin auth login \
  --api-url https://polyweb.example.com \
  --email admin@example.com \
  --password-stdin

uv run polyweb-admin auth status
```

Target URL precedence (`--api-url` > `POLYWEB_API_URL` > profile), HTTPS enforcement outside loopback (`--allow-insecure-http` / `POLYWEB_ALLOW_INSECURE_HTTP`), and hardened XDG credential storage (`0700` dir, `0600` files under `$POLYWEB_CONFIG_DIR` or `~/.config/polyweb`) are shared with [`polyweb`](/cli/search-and-fetch/).

## Secret hygiene and confirmation guards

### Blocked secret flags

`polyweb-admin` rejects secret-carrying CLI flags before argument parsing with exit code `2` so credentials never leak into shell history or process listings:

```text
-p, --pass, --passwd, --password, --passphrase, --secret, --secret-key,
--token, --access-token, --refresh-token, --admin-token, --auth-token,
--bearer-token, --api-key
```

Supply passwords and provider keys through one of three safe channels:

- **Stdin**: `--password-stdin` (`auth login`) or `--secret-stdin` (`vault keys create`, `vault keys rotate`, `cache config-set`, `cache test-connection`, `cache project-models-set`, `cache project-models-test`)
- **Named environment variable**: `--password-env VAR_NAME` or `--secret-env VAR_NAME` (mutually exclusive with stdin flags)
- **Interactive terminal**: omit both flags in a TTY for a masked prompt

When issuing or rotating a project API key (`api-keys issue`, `api-keys rotate`), the full key is displayed once (with a warning on `stderr` in text mode). `system update-start` strips `progress_token` from its output and reports `has_progress_token` instead.

### Destructive command confirmations (`-y` / `--yes`)

Destructive and high-impact operations prompt `[y/N]` on `stderr` when stdin is a TTY. In non-interactive mode (scripts, pipes, CI), they fail immediately with exit code `2` and error code `confirmation_required` unless `-y` / `--yes` is passed:

- `auth delete`
- `projects archive`, `projects transfer-owner`
- `members remove`
- `api-keys rotate`, `api-keys revoke`
- `vault keys rotate`, `vault keys delete`, `vault oauth disconnect`
- `pools delete`, `pools unassign`
- `providers reset-breaker`
- `manual-quota delete`
- `settings copy-apply`
- `retention run`
- `system update-start`

### Paired full-object updates and JSON arguments

Rate and budget updates replace the full object on the server, so `update` commands require paired fields rather than silently resetting defaults:

- `vault keys update`: pass both `--capacity-limit` and `--capacity-window` together, or `--clear-capacity` alone (`--capacity-limit` accepts a non-negative integer or `unlimited`/`none`).
- `pools update`: pass both `--rate-limit` and `--rate-window` together; pass both `--budget-limit` and `--budget-period` (`day`, `week`, `month`) together (or use `--budget-json` / `--clear-budget`).
- On `create` commands, `--capacity-window` and `--rate-window` default to `60` seconds and `--budget-period` defaults to `month`.

Every JSON option (`--body`, `--changes`, `--budget-json`, `--operation-limits-json`) accepts inline JSON, `@path/to/file.json`, or `@-` (stdin).

## Common flags

Accepted at the top level or on any subcommand:

| Flag | Default | Purpose |
| --- | --- | --- |
| `--api-url URL` | env/profile | Override the Polyweb API base URL. |
| `--profile NAME` | active profile | Select a saved profile. |
| `--allow-insecure-http` | `false` | Allow plain `http://` outside loopback. |
| `--output {text,json,compact}` | auto (TTY=`text`, piped=`compact`) | Explicitly set the output format. |
| `--json` / `--compact` | off | Pretty-printed or single-line JSON output. |
| `--schema` | off | Print the compact JSON schema for the command (including `--body` fields) without executing it. |
| `--timeout SECONDS` | `30.0` | HTTP request timeout. |
| `-y`, `--yes` | `false` | Confirm destructive actions without prompting. |

### On-demand command and schema discovery (`describe` / `--schema`)

```bash
# Compact index of all commands with destructive and JSON-body markers
uv run polyweb-admin describe
uv run polyweb-admin describe --query limit

# Inspect required arguments and compact JSON Schema for any --body command
uv run polyweb-admin settings system-set --schema
uv run polyweb-admin describe limits update
```

## Command groups

### `auth` — Sessions and profiles

| Command | Options / notes |
| --- | --- |
| `auth login` | `--email EMAIL` (required), `--password-stdin` \| `--password-env VAR`, `--activate` |
| `auth logout` | Revoke the remote session and clear local human tokens (preserves stored `api_key`). |
| `auth refresh` | Force-rotate the access and refresh token pair. |
| `auth status` | Verify active identity, `auth_source`, refresh status, and system permissions. |
| `auth profiles` | List saved profiles (`*` marks active). |
| `auth use <target_profile>` | Set the active profile. |
| `auth delete <target_profile>` | Delete profile and stored credentials (`--yes`). |

### `projects`, `permissions`, `members`, and `api-keys`

| Group | Subcommands and key options |
| --- | --- |
| `projects` | `list [--system] [--active-only]` · `create <name> [--slug SLUG] [--admin-user-id UUID \| --admin-email EMAIL]` · `archive <project_id>` (`--yes`) · `access <project_id>` · `provider-owner <project_id>` · `transfer-owner <project_id> --user-id UUID` (`--yes`) |
| `permissions` | `catalog` — list all permission bits, actions, and presets. |
| `members` | `list <project_id>` · `add <project_id> (--user-id UUID \| --email EMAIL) [--role project_member\|project_admin] [--permissions INT]` · `update <project_id> <user_id> [--role admin\|developer\|project_admin\|project_member] [--status active\|suspended] [--permissions INT]` · `bulk-update <project_id> --changes JSON` · `remove <project_id> <user_id>` (`--yes`) |
| `api-keys` | `list <project_id>` · `issue <project_id> --label LABEL [--scope search.execute\|fetch.execute ...] [--expires-at ISO \| --no-expiry]` · `rotate <project_id> <key_id> [--overlap-seconds INT] [--expires-at ISO \| --no-expiry]` (`--yes`) · `revoke <project_id> <key_id>` (`--yes`) |

### `vault`, `pools`, and `bindings`

| Group | Subcommands and key options |
| --- | --- |
| `vault keys` | `list` · `create --provider SLUG --label LABEL [--auth-mode api_key\|oauth\|keyless] [--capacity-limit N\|unlimited] [--capacity-window SEC] [--overcommit \| --no-overcommit] [--contention-mode equal\|ratio] [--secret-stdin \| --secret-env VAR]` · `update <key_id> [--label LABEL] [--capacity-limit ... --capacity-window ... \| --clear-capacity] [--overcommit \| --no-overcommit] [--contention-mode equal\|ratio]` · `rotate <key_id> --expected-generation INT [--secret-stdin \| --secret-env VAR]` (`--yes`) · `delete <key_id>` (`--yes`) |
| `vault oauth` | `start <key_id>` · `poll <key_id>` · `status <key_id>` · `disconnect <key_id>` (`--yes`) |
| `vault projects` | `vault projects` — list projects eligible for vault pool assignment. |
| `pools` | `list <key_id>` · `create <key_id> --label LABEL [--project UUID] [--rate-limit N\|unlimited] [--rate-window SEC] [--budget-limit DEC [--budget-period day\|week\|month] \| --budget-json JSON] [--operation search\|fetch ...] [--operation-limits-json JSON]` · `get <pool_id>` · `update <pool_id>` (same optional flags except `--project`, plus `--clear-budget`, `--clear-operation-limits`; paired rate/budget required) · `delete <pool_id>` (`--yes`) · `assign <pool_id> --project UUID` · `unassign <pool_id>` (`--yes`) · `copy <pool_id> --project UUID [--label LABEL]` |
| `bindings` | `pools <project_id>` · `providers <project_id>` · `list <project_id>` · `credentials <project_id>` · `routing-get <project_id>` · `routing-set <project_id> <search\|fetch> --strategy free_first\|lowest_cost\|custom [--order slug1,slug2]` |

### `providers`, `routing`, `manual-quota`, and `limits`

| Group | Subcommands and key options |
| --- | --- |
| `providers` | `list` · `prices` · `get <provider_id>` · `update <provider_id> [--enabled \| --disabled] [--reset-schedule STR] [--body JSON]` (`priority` is rejected) · `test <provider_id>` · `reset-breaker <provider_id>` (`--yes`) |
| `routing` | `get` · `set [--fallback-policy chained\|first_only] [--max-attempts INT] [--body JSON]` |
| `manual-quota` | `get <provider_id>` · `set <provider_id> [--billing-start DATE] [--billing-end DATE] [--allowance DEC] [--current-usage DEC] [--note STR] [--body JSON]` · `delete <provider_id>` (`--yes`) — all three accept optional `--credential-id UUID` \| `--pool-id UUID`. |
| `limits` | `get <provider_id>` · `update <provider_id> <keyless\|keyed> <search\|fetch> --body JSON` · `set-budget <provider_id> <keyless\|keyed> --body JSON` · `history <provider_id> [--auth-mode keyless\|keyed] [--limit INT (default 50)] [--cursor STR]` · `sync <provider_id>` · `keys <provider_id>` · `sync-key <provider_id> <key_id>` |

### `cache` — System and project cache configuration

| Command | Options / notes |
| --- | --- |
| `cache config-get` | Show system cache infrastructure config, active `embedding_fingerprint`, `effective_qdrant_collection`, and configured secret slots. |
| `cache config-set` | `--body JSON` (`expected_revision` + `config`), optional `--secret-slot qdrant\|embedding\|rerank\|classifier`, `--clear-secret SLOT` (repeatable), `--secret-stdin \| --secret-env VAR`. |
| `cache test-connection` | `--target embedding\|rerank\|vector_store\|classifier` `[--body JSON]` `[--secret-stdin \| --secret-env VAR]` — SSRF-safe live probe (including embedding dimension detection). |
| `cache project-models-get <project_id>` | Show per-project reranker and volatility classifier overrides alongside system defaults and configured secret slots. |
| `cache project-models-set <project_id>` | `--body JSON` (`expected_revision` + `config`), optional `--secret-slot rerank\|classifier`, `--clear-secret SLOT` (repeatable), `--secret-stdin \| --secret-env VAR`. |
| `cache project-models-test <project_id>` | `--target rerank\|classifier` `[--body JSON]` `[--secret-stdin \| --secret-env VAR]` — probe a project override before saving. |
| `cache classify <query>` | `[--backend heuristic\|systemone_http]` `[--operation search\|fetch]` — test volatility classification and recommended TTL. |

### `settings`, `traces`, `usage`, `retention`, and `system`

| Group | Subcommands and key options |
| --- | --- |
| `settings` | `system-get` · `system-set --body JSON` · `project-get <project_id>` · `project-set <project_id> --body JSON` · `copy-preview <target_project_id> --body JSON` · `copy-apply <target_project_id> --body JSON` (`--yes`) |
| `traces` | `list <project_id> [--limit INT (default 50)] [--operation search\|fetch] [--outcome success\|partial\|error] [--cursor STR]` · `get <project_id> <trace_id>` (32-char lowercase hex) |
| `usage` | `project <project_id>` · `project-dashboard <project_id>` · `system-stats` · `system-dashboard` — all four accept `--limit INT` (default `20`). |
| `retention` | `run <project_id> --data-class traces\|usage\|audit [--cutoff ISO]` (`--yes`) |
| `system` | `version` · `update-plan [--channel stable\|beta\|nightly] [--target-version SEMVER]` · `update-start --target-version SEMVER [--channel stable\|beta\|nightly] [--idempotency-key STR]` (`--yes`) |

## Examples

```bash
# Create a project and issue a scoped project API key
uv run polyweb-admin projects create "Research Bot" --slug research-bot
uv run polyweb-admin api-keys issue PROJECT_UUID --label ci-agent --scope search.execute

# Add a vault key from stdin and assign a budgeted pool to a project
printf '%s' "$EXA_API_KEY" | uv run polyweb-admin vault keys create \
  --provider exa --label prod-exa --secret-stdin
uv run polyweb-admin pools create KEY_UUID \
  --label research-pool --project PROJECT_UUID \
  --rate-limit 60 --rate-window 60 \
  --budget-limit 25 --budget-period month

# Inspect recent error traces as JSON
uv run polyweb-admin traces list PROJECT_UUID --outcome error --limit 10 --json

# Preview and apply settings copy from a JSON file
uv run polyweb-admin settings copy-preview TARGET_UUID --body @copy.json
uv run polyweb-admin settings copy-apply TARGET_UUID --body @copy.json --yes

# Inspect system cache config and test a volatility query
uv run polyweb-admin cache config-get
uv run polyweb-admin cache classify "latest NVDA stock price" --operation search
uv run polyweb-admin cache project-models-get PROJECT_UUID
```

## Output formats and exit codes

`polyweb-admin` auto-detects TTYs (human-readable text on a TTY, compact single-line JSON when piped; pass `--json` for pretty-printed JSON or `--output text` for plain text) and uses the same `stderr` error redaction and exit codes (`0`–`5`) as [`polyweb`](/cli/search-and-fetch/):

| Code | Name | Meaning |
| --- | --- | --- |
| `0` | `OK` | Command succeeded. |
| `1` | `ERROR` | Server error, conflict (`409`), transport failure, or invalid response. |
| `2` | `USAGE` | Invalid arguments, validation error, blocked secret flag, or missing `--yes` (`confirmation_required`). |
| `3` | `AUTH` | Unauthenticated (`401`), forbidden (`403`), policy denied, or project API key rejected. |
| `4` | `NOT_FOUND` | Resource or profile not found (`404`). |
| `5` | `RETRYABLE` | Rate limit (`429`), payment/budget denial (`402`), or upstream/service unavailable (`502`/`503`). |

## Next steps

- [Admin MCP server](/mcp/admin/): expose these control-plane operations to an AI agent with policy guardrails.
- [Search and fetch CLI (`polyweb`)](/cli/search-and-fetch/): run searches and fetches from the terminal.
- [Admin accounts](/setup/admin-accounts/): create or manage `system_admin` accounts via `polyweb-users`.
