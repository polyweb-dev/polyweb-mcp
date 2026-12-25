---
title: Configuration
description: Every Polyweb environment variable, its default, and what it does.
---

Polyweb reads settings from environment variables. Values in the shell win over values in the `.env` file at the repository root. Create that file once with `cp .env.example .env`.

In Docker, Compose passes `.env` to the API server and the MCP server. After you edit it, run `docker compose up -d` to apply the change.

## What you must set

| Variable | Needed for | Notes |
| --- | --- | --- |
| `POLYWEB_AUTH_JWT_SECRET` | Accounts and sign-in | At least 32 bytes. Generate one with `openssl rand -hex 32`. |
| `POLYWEB_AUTH_BROWSER_ORIGINS` | Dashboard sign-in | Required. The exact address of the dashboard as a JSON list, such as `["http://localhost:3000"]`. |
| `POLYWEB_API_PORT`, `POLYWEB_MCP_PORT` | Manual setup only | No default. Docker sets its own ports. |

Provider keys never go in `.env`. Add them in the dashboard, where they are stored encrypted in the vault.

## Sign-in from a browser

The dashboard keeps its refresh credential in a strict cookie. The API server only sends that cookie to origins you list in `POLYWEB_AUTH_BROWSER_ORIGINS`. With an empty list, sign-in fails with "The server returned a refresh credential to the browser." If you change `UI_PORT`, change the origin to match.

List exact origins as a JSON array.

```dotenv
POLYWEB_AUTH_BROWSER_ORIGINS=["http://localhost:3000","https://search.example.com"]
```

Each entry is a scheme, host, and optional port. Wildcards, paths, and trailing slashes are rejected. Outside loopback addresses such as `localhost`, the origin must use `https`. If you open the dashboard at `http://127.0.0.1:3000`, list that origin instead of `localhost`, since they are different origins.

To serve Polyweb on a network, put an HTTPS reverse proxy in front of it. Then set the origin to your public address, and set `POLYWEB_AUTH_ISSUER_URL` and `POLYWEB_MCP_RESOURCE_URL` to your public `https` URLs.

## Ports and addresses

| Variable | Default | Meaning |
| --- | --- | --- |
| `UI_PORT` | `3000` | Docker host port for the dashboard. |
| `API_PORT` | `8001` | Docker host port for the API server. |
| `MCP_PORT` | `8000` | Docker host port for the MCP server. |
| `ADMIN_MCP_PORT` | `8010` | Docker host port for the opt-in Admin MCP server (`--profile admin-mcp`). |
| `QDRANT_PORT` | `6333` | Docker host port for the opt-in Qdrant vector store (`--profile qdrant`). |
| `EMBEDDINGS_PORT` | `7997` | Docker host port for the opt-in local embeddings server (`--profile embeddings`, model set by `POLYWEB_EMBEDDING_MODEL`, default `jinaai/jina-embeddings-v2-small-en`). |
| `POLYWEB_API_HOST` | `127.0.0.1` | Address the API server binds to (manual setup). |
| `POLYWEB_API_PORT` | none | API server port (manual setup). |
| `POLYWEB_MCP_HOST` | `127.0.0.1` | Address the MCP server binds to (manual setup). |
| `POLYWEB_MCP_PORT` | none | MCP server port (manual setup). |
| `VITE_PORT` | `5174` | Dashboard dev server port (manual setup). |
| `VITE_BACKEND_URL` | `http://127.0.0.1:$POLYWEB_API_PORT` | API server the dashboard dev server proxies to. |

The Docker settings above change only the host side. Inside the containers the ports stay `80` (dashboard), `8001`, and `8000`.

## MCP execution

| Variable | Default | Meaning |
| --- | --- | --- |
| `POLYWEB_EXECUTION_AUTHORITY_URL` | none | API execution authority URL. Compose sets `http://api:8001` for MCP. Use HTTP only on a trusted network. See [MCP-to-API execution forwarding](/reference/security/#mcp-to-api-execution-forwarding). |
| `POLYWEB_EXECUTION_MCP_STANDALONE` | `false` | Set to `true` for an exclusive standalone MCP execution authority. |

For a manual setup, set the authority URL to the API address. The API and MCP then share one execution authority. Without a URL or standalone mode, the MCP server refuses to start.

## Storage

| Variable | Default | Meaning |
| --- | --- | --- |
| `POLYWEB_DB` | `polyweb.db` | Path of the SQLite database. Docker sets it to `/data/polyweb.db`, and `.env.example` sets `POLYWEB.db`. |
| `POLYWEB_DB_AUTO_UPGRADE` | `true` | Automatically run pending Alembic migrations at startup. |
| `POLYWEB_ENCRYPTION_KEY_FILE` | `~/.local/share/polyweb/.secret_key` | File holding the master key for the vault. Docker sets it to `/data/.secret_key`. |
| `POLYWEB_ENCRYPTION_KEY` | none | Inline vault master key alternative to `POLYWEB_ENCRYPTION_KEY_FILE`. |
| `POLYWEB_ENCRYPTION_RETIRED_KEY_FILES` | none | Comma-separated paths to retired vault key files used to decrypt old secrets during key rotation. |
| `POLYWEB_ENCRYPTION_RETIRED_KEYS` | none | Comma-separated retired inline vault keys used during key rotation. |

Docker forces `POLYWEB_DB` and `POLYWEB_ENCRYPTION_KEY_FILE`, so changing them in `.env` has no effect there. The master key file is created on first start.

## Caching and result replay

| Variable | Default | Meaning |
| --- | --- | --- |
| `POLYWEB_CACHE_ENABLED` | `true` | Master switch for the tiered search/fetch cache. |
| `POLYWEB_CACHE_DB` | `<db-stem>-cache.db` beside `POLYWEB_DB` | Path to the companion SQLite cache database. |
| `POLYWEB_CACHE_ALLOW_PRIVATE_ENDPOINTS` | `false` | Allow `localhost`, LAN, and Docker-internal hostnames (such as `http://qdrant:6333` or `http://embeddings:7997`) for cache model and vector-store endpoints. |
| `POLYWEB_RESULT_REPLAY_TTL_SECONDS` | `900` | Lifetime of entries in the in-memory result replay buffer (`GET /results/{request_id}` and MCP `get_result`). |
| `POLYWEB_RESULT_REPLAY_MAX_ENTRIES` | `500` | Maximum responses retained in the replay buffer before LRU eviction. |
| `POLYWEB_RESULT_REPLAY_MAX_TOTAL_BYTES` | `33554432` (32 MiB) | Total memory cap for the replay buffer. |
| `POLYWEB_RESULT_REPLAY_MAX_ENTRY_BYTES` | `4194304` (4 MiB) | Maximum single-response size eligible for replay storage. |

## Execution queue and timeouts

| Variable | Default | Meaning |
| --- | --- | --- |
| `POLYWEB_EXECUTION_FORWARD_TIMEOUT_SECONDS` | `30` | Timeout when MCP forwards an execution request to the API authority. |
| `POLYWEB_EXECUTION_REQUEST_TIMEOUT_SECONDS` | `300` | Maximum wall-clock duration for one search or fetch request. |
| `POLYWEB_EXECUTION_QUEUE_MAX_WAIT_MS` | `5000` | Maximum time a request waits in the execution queue before returning `429`. |
| `POLYWEB_EXECUTION_QUEUE_MAX_REQUESTS` | `100` | Maximum queued requests before returning `429`. |
| `POLYWEB_EXECUTION_QUEUE_MAX_BYTES` | `1000000` | Maximum total queued payload size in bytes. |
| `POLYWEB_EXECUTION_QUEUE_MAX_CONCURRENCY` | `100` | Maximum concurrent in-flight executions across the instance. |
| `POLYWEB_EXECUTION_PROJECT_MAX_CONCURRENCY` | `100` | Maximum concurrent in-flight executions per project. |
| `POLYWEB_SCRAPECREATORS_MAX_CONCURRENCY` | `16` | Authority-wide ScrapeCreators concurrency cap across workers, probes, balance syncs, and retries (hard ceiling `499`). |

## Releases and updater

| Variable | Default | Meaning |
| --- | --- | --- |
| `POLYWEB_RELEASE_CHANNEL` | `beta` | Release channel checked on **Settings → Administration → Updates** (`stable`, `beta`, `nightly`). |
| `POLYWEB_RELEASE_MANIFEST_URL` | none | Override URL for the signed release manifest. |
| `POLYWEB_UPDATER_URL` | none | URL of the host updater sidecar that applies digest-pinned upgrades. |
| `POLYWEB_UPDATER_HMAC_SECRET` | none | Shared HMAC secret authenticating requests to the host updater. |
| `POLYWEB_UPDATER_PROGRESS_BASE_URL` | none | Base URL for streaming updater progress logs. |

## Sign-in tokens

| Variable | Default | Meaning |
| --- | --- | --- |
| `POLYWEB_AUTH_JWT_LIFETIME_SECONDS` | `900` | Lifetime of an access token. |
| `POLYWEB_AUTH_REFRESH_LIFETIME_SECONDS` | `604800` | Lifetime of a sign-in session (seven days). It must be longer than the access token lifetime. |
| `POLYWEB_AUTH_ISSUER_URL` | none | Public `https` URL of the API server, for use behind a proxy. |
| `POLYWEB_MCP_RESOURCE_URL` | none | Public `https` URL of the MCP server, for use behind a proxy. |

## Providers, tracing, and logging

| Variable | Default | Meaning |
| --- | --- | --- |
| `POLYWEB_OTEL_PROCESSOR` | `database` | `database` stores traces in SQLite. `none` turns tracing off. |
| `POLYWEB_OTEL_SERVICE_NAME` | `polyweb` | Service name attached to OpenTelemetry spans. |
| `POLYWEB_LOG_LEVEL` | `INFO` | Log level. |
| `POLYWEB_ENVIRONMENT` | `development` | `development`, `test`, or `production`. |
| `POLYWEB_HTTP_TIMEOUT_SECONDS` | `20` | Timeout for provider requests. |
| `POLYWEB_HTTP_CONNECT_TIMEOUT_SECONDS` | `5` | Connect timeout for provider requests. |
| `POLYWEB_HTTP_MAX_CONNECTIONS` | `200` | Size of the provider connection pool (`.env.example` sets `20`). |
| `POLYWEB_HTTP_MAX_KEEPALIVE_CONNECTIONS` | `100` | Idle connections kept open (`.env.example` sets `10`). |
| `POLYWEB_USER_AGENT` | `Polyweb/0.1` | User agent sent to providers. |
| `POLYWEB_SEARCH_MAX_CHARS_TOTAL` | `200000` | Most characters of result text one search response returns. Requests can lower it, never raise it. |
| `POLYWEB_PROVIDER_CONFIG_OVERRIDES` | none | One-line JSON that overrides a provider's `enabled`, `priority`, `free_tier_estimates`, or `reset_schedule`. |

Traces contain query text and fetched content, and they stay in the database until you delete them.

An override looks like this. Valid provider names are `exa`, `firecrawl`, `tavily`, `parallel`, `scrapecreators`, `serper`, `you`, `brave`, `keenable`, and `tinyfish`. A lower `priority` is preferred. ScrapeCreators ships disabled by default (`enable_mask=6`) for staged release.

```dotenv
POLYWEB_PROVIDER_CONFIG_OVERRIDES={"exa": {"priority": 10, "reset_schedule": "monthly"}, "tavily": {"enabled": false}}
```

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| The server refuses to start with a lifetime error | Make `POLYWEB_AUTH_REFRESH_LIFETIME_SECONDS` larger than `POLYWEB_AUTH_JWT_LIFETIME_SECONDS`. |
| The server refuses to start with an origins error | Use exact origins only, and `https` outside loopback. |
| A provider key in `.env` has no effect | Polyweb never reads provider keys from `.env`. Add them in the dashboard, where they are stored in the encrypted vault. |
