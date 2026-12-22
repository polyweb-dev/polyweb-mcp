---
title: Search and fetch CLI (polyweb)
description: Run web search, page fetch, health checks, and profile configuration from the terminal with the polyweb command.
---

The `polyweb` CLI is Polyweb's data-plane command-line client. It calls the same `/search` and `/fetch` endpoints as the [REST API](/api/overview/) and [MCP server](/mcp/connect/), runs the same provider routing and limit checks, and records the same traces.

For control-plane administration (projects, members, vault keys, providers, settings, and observability), use [`polyweb-admin`](/cli/admin/).

## Quick start

Configure a profile pointing at your Polyweb API server, store a project API key (`fs_live_*`), and run a search:

```bash
uv run polyweb config set --api-url http://127.0.0.1:8001 --activate
printf '%s\n' "$POLYWEB_API_KEY" | uv run polyweb config set-api-key --api-key-stdin
uv run polyweb search "solar panel prices" --limit 5
uv run polyweb fetch https://example.com --raw
```

If you already export `POLYWEB_API_URL` and `POLYWEB_API_KEY`, you can skip `polyweb config`:

```bash
export POLYWEB_API_URL="http://127.0.0.1:8001"
export POLYWEB_API_KEY="fs_live_REPLACE_ME"
uv run polyweb search "solar panel prices" --limit 5
```

## Authentication and target precedence

`polyweb` resolves the target API URL, project ID, and credential in this order:

1. **API URL**: `--api-url` > `POLYWEB_API_URL` > active or selected profile's `api_url`.
2. **Project ID**: `--project` > `POLYWEB_PROJECT_ID` > profile's `default_project_id`.
3. **Credential**:
   1. `POLYWEB_API_KEY` environment variable (project API key, `fs_live_*`)
   2. `POLYWEB_ADMIN_TOKEN` environment variable (human access token)
   3. Profile's stored `api_key` (saved with `polyweb config set-api-key`)
   4. Profile's stored human session (saved with [`polyweb-admin auth login`](/cli/admin/), refreshed automatically using a cross-process file lock)

With a project API key, `--project` is optional (if provided, it must match the key's project). With a human session token, a project ID is required. See [Authentication and keys](/concepts/authentication/).

### HTTPS and credential storage

- Plain `http://` is permitted only for loopback hosts (`localhost`, `127.0.0.1`, `::1`). Non-loopback URLs require `https://` unless you pass `--allow-insecure-http`, set `POLYWEB_ALLOW_INSECURE_HTTP=true`, or save `allow_insecure_http` on the profile.
- Profiles and credentials live in `$POLYWEB_CONFIG_DIR`, or `$XDG_CONFIG_HOME/polyweb`, or `~/.config/polyweb` (`profiles.json` and `credentials.json`). Polyweb enforces `0700` directory permissions, `0600` credential file permissions, atomic writes, and symlink rejection.
- Passing secrets on the command line (such as `--api-key`, `--token`, `--bearer-token`, `--password`, or `-p`) is rejected before argument parsing with exit code `2`.

## Commands

### `polyweb search <query>`

Search the web across configured providers.

```bash
uv run polyweb search "battery storage recycling" \
  --limit 5 \
  --mode fast \
  --domain energy.gov \
  --routing-mode prefer \
  --provider exa
```

| Flag | Values / type | Purpose |
| --- | --- | --- |
| `--limit` | integer | Maximum results to return. |
| `--mode` | `turbo`, `fast`, `basic`, `advanced` | Provider search depth preset. |
| `--domain` | string (repeatable) | Restrict results to one or more domains. |
| `--fanout` | flag | Enable multi-provider fanout search. |
| `--extra-bundles` | integer | Request extra search result bundles where supported. |
| `--language` | string | Language hint. |
| `--country` | string | Country code (`country_code`). |
| `--max-chars-per-result` | integer | Cap text characters kept per search result. |
| `--max-chars-total` | integer | Cap total text characters kept across all results. |

### `polyweb fetch <url>`

Fetch and extract one web document.

```bash
uv run polyweb fetch https://example.com/article --max-chars 12000
uv run polyweb fetch https://example.com/article --raw > article.md
```

| Flag | Values / type | Purpose |
| --- | --- | --- |
| `--max-chars` | integer | Cap extracted content length. |
| `--pdf-pages` | integer | Maximum PDF pages to extract. |
| `--json-extract` | flag | Request structured JSON extraction where supported. |
| `--enhanced` | flag | Request enhanced rendering/extraction where supported. |
| `--zero-data-retention` | flag | Request zero-data-retention mode where supported. |
| `--raw` | flag | Write raw `document.content` directly to stdout without headers or JSON wrapping. |

### Shared execution flags (`search` and `fetch`)

| Flag | Values / default | Purpose |
| --- | --- | --- |
| `--routing-mode` | `auto` (default), `prefer`, `require`, `fanout` | Provider selection policy. |
| `--cache-mode` | `auto` (default), `live`, `cached` | Cache lookup policy ([Caching and result replay](/concepts/caching/)). |
| `--provider` | slug (repeatable) | Target provider(s) for `prefer`, `require`, or `fanout`. |
| `--no-fallback` | flag | Disable fallback to other providers on failure. |
| `--deadline-ms` | positive integer | Relative request deadline in milliseconds from now (sent as `X-Polyweb-Deadline-Ms`). |
| `--binding-id` | string | Pin execution to a specific project binding ID. |
| `--provider-options` | JSON, `@file.json`, or `@-` | Provider-specific options object ([Request options](/providers/request-options/)); discover keys offline via `polyweb options`. |
| `--project` | UUID | Project ID (overrides `POLYWEB_PROJECT_ID` and profile default). |
| `--slim` | flag | Omit `waterfall`, `provider_metadata`, `participating_providers`, and verbose `usage` fields from JSON output (retains `request_id` and `cache`). |

### `polyweb options <search|fetch> [provider]`

Inspect valid `providerOptions` keys and types offline (no API URL or key required). Defaults to compact signature text even when piped; pass `--schema`, `--compact`, or `--json` for structured JSON.

```bash
uv run polyweb options search
uv run polyweb options search tavily
uv run polyweb options fetch firecrawl --query actions
uv run polyweb options search brave --schema --compact
```

| Flag | Values / type | Purpose |
| --- | --- | --- |
| `-q`, `--query` | one or more words | Filter option names, enums, descriptions, or route catalogs by keyword. |
| `--schema` | flag | Emit compacted JSON Schema (compact JSON by default; cannot be combined with `--text`). |

### `polyweb result <request_id>`

Replay a stored non-ZDR search or fetch response (`GET /results/{request_id}`) without re-calling or billing a provider:

```bash
uv run polyweb result 4bf92f3577b34da6a3ce929d0e0e4736 --view summary --text
uv run polyweb result 4bf92f3577b34da6a3ce929d0e0e4736 --view full --compact
```

| Flag | Values / default | Purpose |
| --- | --- | --- |
| `--view` | `summary` (default), `full` | Return compact summary metadata or the full stored payload. |
| `--deadline-ms` | positive integer | Relative request deadline in milliseconds from now. |

### `polyweb health`

Check API liveness (`GET /health`) or readiness (`GET /health/ready`):

```bash
uv run polyweb health
uv run polyweb health --ready
```

### `polyweb config`

Manage local client profiles and stored project API keys.

| Command | Purpose |
| --- | --- |
| `polyweb config set --api-url URL [--profile NAME] [--default-project UUID] [--allow-insecure-http] [--activate]` | Create or update a profile. |
| `polyweb config set-api-key [--profile NAME] [--api-key-stdin]` | Store a validated `fs_live_*` key via stdin or a masked terminal prompt. |
| `polyweb config clear-api-key [--profile NAME]` | Remove the stored API key while keeping any human session intact. |
| `polyweb config show [--profile NAME]` | Print resolved target settings and `has_api_key` / `has_session` status (never raw secrets). |
| `polyweb config profiles` | List all saved profiles, marking the active profile with `*`. |
| `polyweb config use <target_profile>` | Switch the active profile. |

## Common flags

Accepted before or after any subcommand:

| Flag | Default | Purpose |
| --- | --- | --- |
| `--api-url URL` | from env/profile | Override the Polyweb API base URL. |
| `--profile NAME` | active profile | Select a saved profile. |
| `--allow-insecure-http` | `false` | Allow plain `http://` outside loopback. |
| `--output {text,json,compact}` | auto (TTY) | Explicitly set the output format. |
| `--text` | off | Shorthand for `--output text` (smallest output for agents). |
| `--json` | off | Shorthand for `--output json`. |
| `--compact` | off | Shorthand for `--output compact`. |
| `--timeout SECONDS` | `30.0` | HTTP request timeout (positive number). |

## Environment variables

| Variable | Purpose |
| --- | --- |
| `POLYWEB_API_URL` | Default API base URL when `--api-url` is not passed. |
| `POLYWEB_API_KEY` | Project API key (`fs_live_*`); highest credential priority for `polyweb`. |
| `POLYWEB_ADMIN_TOKEN` | Human access token fallback when `POLYWEB_API_KEY` is unset. |
| `POLYWEB_PROJECT_ID` | Default project UUID when `--project` is not passed. |
| `POLYWEB_PROFILE` | Profile name override when `--profile` is not passed. |
| `POLYWEB_CONFIG_DIR` | Override config directory (defaults to `$XDG_CONFIG_HOME/polyweb` or `~/.config/polyweb`). |
| `POLYWEB_ALLOW_INSECURE_HTTP` | Boolean (`true`/`false`, `1`/`0`, `yes`/`no`) allowing non-loopback `http://`. |

## Output formats and piping

When no format flag is given, `polyweb` checks whether `stdout` is an interactive terminal:

- **Interactive terminal (TTY)**: prints concise human-readable text, including `cache=<tier>` when caching evaluated the call.
- **Piped or redirected stdout**: automatically switches to pretty-printed JSON so scripts (`jq`, subshells) work without extra flags.

Override automatic detection at any time with `--text`, `--json`, `--compact` (single-line JSON), `--slim`, `--output text`, or `fetch --raw`:

```bash
# Auto-JSON when piped to jq
uv run polyweb search "polyweb" --limit 3 | jq -r '.results[].url'

# Slim single-line JSON without waterfall/usage bloat
uv run polyweb search "polyweb" --slim --compact

# Force compact human/agent-readable text even when redirected
uv run polyweb search "polyweb" --text > results.txt
```

Errors are always written to `stderr` (as JSON when JSON/compact output is active, or `error [<code>]: <detail>` in text mode) with tokens and API keys redacted.

## Exit codes

| Code | Name | Meaning |
| --- | --- | --- |
| `0` | `OK` | Command succeeded. |
| `1` | `ERROR` | Server error, conflict (`409`), transport failure, or invalid API response. |
| `2` | `USAGE` | Invalid arguments, validation error, or blocked secret flag on the command line. |
| `3` | `AUTH` | Unauthenticated (`401`), forbidden (`403`), or policy denied. |
| `4` | `NOT_FOUND` | Resource or profile not found (`404`). |
| `5` | `RETRYABLE` | Rate limit (`429`), payment/budget denial (`402`), or upstream/service unavailable (`502`/`503`). |

## Next steps

- [Admin CLI (`polyweb-admin`)](/cli/admin/): manage projects, vault keys, providers, and settings from the terminal.
- [Authentication and keys](/concepts/authentication/): how project API keys differ from human sessions.
- [Request options](/providers/request-options/): provider-specific JSON fields for `--provider-options`.
