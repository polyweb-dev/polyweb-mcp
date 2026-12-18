---
title: Overview and auth
description: Base URL, authentication, headers, and error codes for the Polyweb REST API.
---

The REST API runs `search`, `fetch`, result replay, and caller status checks from your own code. If an AI agent does the work, use the [MCP server](/mcp/connect/); for terminal workflows and scripting, use the [CLI](/cli/search-and-fetch/). All three run the same operations with the same routing, caching, and traces.

## Base URL

With Docker the API server listens at `http://localhost:8001` (host port `API_PORT`). Replace `localhost` with your server's address if you call it from another machine. In a manual setup the port comes from `POLYWEB_API_PORT`. Interactive Swagger docs are at `/docs`, and the OpenAPI schema is at `/openapi.json`.

## Authentication

Every request needs an `Authorization: Bearer ...` header. There are no anonymous calls.

For `POST /search`, `POST /fetch`, `GET /budget`, `GET /providers/health`, and `GET /results/{request_id}`, use a project API key. It looks like `fs_live_<prefix>_<secret>` and belongs to one project. The key needs the `search.execute` scope to search and `fetch.execute` to fetch. You create keys on the project's API keys page ([Project API keys](/dashboard/api-keys/)).

```bash
curl -X POST http://localhost:8001/search \
  -H "Authorization: Bearer fs_live_REPLACE_ME" \
  -H "Content-Type: application/json" \
  -d '{"query": "solar panel prices", "limit": 5}'
```

With a key, `project_id` in the body is optional. If you send it, it must be the key's own project.

You can also call `search` and `fetch` with a sign-in access token, as yourself. In that case `project_id` is required, and you need permission to run searches in that project. Get a token with the sign-in form (`username` holds the email):

```bash
curl -X POST http://localhost:8001/auth/jwt/login \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "username=you@example.com&password=YOUR_PASSWORD"
```

The response contains `access_token`, `refresh_token`, `token_type` (`bearer`), `expires_in` (900 seconds by default), and `refresh_expires_in` (604800 seconds by default). Send the access token as the Bearer value. Rotate it with `POST /auth/jwt/refresh`, sending the refresh token as the Bearer value. Project API keys are never accepted on account, control, or refresh routes, and sign-in tokens are never accepted by the MCP server. For the full picture, see [Authentication and keys](/concepts/authentication/).

## Data-plane and caller routes

| Method and path | Purpose |
| --- | --- |
| `POST /search` | Search the web. See [POST /search](/api/search/). |
| `POST /fetch` | Read one URL. See [POST /fetch](/api/fetch/). |
| `GET /budget` | Check remaining project pool USD budgets and provider quota status (`?project_id=UUID` required for human sessions). |
| `GET /providers/health` | Check per-provider configuration, routability, circuit state, and health (`?project_id=UUID` required for human sessions). |
| `GET /results/{request_id}` | Replay a recent search or fetch response (`?view=full\|summary`, default `full`; `Cache-Control: no-store`). Never calls a provider or bills. |

Request bodies are JSON, capped at 1 MiB (larger bodies get `413` with `request body is too large`). Unknown fields in the body are rejected with `422`.

### Caller status and replay endpoints

- **`GET /budget`**: Returns per-provider pool USD budgets (`cap_usd`, `spent_usd`, `remaining_usd`, `window`, `reset_at`, `exhausted`) and provider quota allowances (`unit`, `allowance`, `remaining`, `window`, `reset_at`, `confidence`, `exhausted`).
- **`GET /providers/health`**: Returns per-provider `configured`, `search_enabled`, `fetch_enabled`, `status` (`healthy`, `degraded`, `unavailable`, `exhausted`, `rate_limited`, `unconfigured`, `unknown`), `routable`, `reason`, `circuit_state`, `retry_after_seconds`, `reset_at`, `last_success_at`, and `last_error_at`.
- **`GET /results/{request_id}`**: Retrieves a stored non-ZDR response by `usage.request_id` (or `X-Request-Id` / `X-Trace-Id`) within the replay TTL window. See [Caching and result replay](/concepts/caching/#scoped-result-replay).

### Cache control-plane routes (human session)

Control-plane cache management is available to authenticated human sessions under `/api/v1/` (and wrapped by [`polyweb-admin cache`](/cli/admin/#cache--system-and-project-cache-configuration) and [Admin MCP](/mcp/admin/)):

- **System cache**: `GET/PUT /api/v1/system/cache/config`, `POST /api/v1/system/cache/test-connection`, `POST /api/v1/system/cache/systemone/classify`, `GET /api/v1/system/cache/metrics`, `POST /api/v1/system/cache/cleanup`.
- **Account cache**: `DELETE /api/v1/account/cache`.
- **Project cache**: `GET/PUT /api/v1/projects/{project_id}/cache/models`, `POST /api/v1/projects/{project_id}/cache/models/test-connection`, `GET /api/v1/projects/{project_id}/cache/metrics`, `POST /api/v1/projects/{project_id}/cache/cleanup`, `DELETE /api/v1/projects/{project_id}/cache`, `GET /api/v1/projects/{project_id}/cache/entries`, `PATCH/DELETE /api/v1/projects/{project_id}/cache/entries/{entry_id}`.

## Headers

| Header | Direction | Meaning |
| --- | --- | --- |
| `Authorization` | request | `Bearer fs_live_...` or a sign-in access token. A missing, duplicated, or non-Bearer header gives `401`. |
| `X-Polyweb-Deadline-Ms` | request, optional | Unix time in milliseconds by which you want the call to finish. It can only shorten the server's own timeout (300 seconds by default), never extend it. |
| `X-Trace-Id` | response | The 32-character hex id of the trace for this call. Find it on the **Activity** page ([Activity and traces](/dashboard/activity/)). |
| `X-Request-Id` | response | Matches `X-Trace-Id`; pass it to `GET /results/{request_id}` or MCP `get_result` to replay the response. |
| `Retry-After` | response, on `429` | Seconds to wait before you retry. |
| `WWW-Authenticate: Bearer` | response, on `401` | Standard challenge. |

## Errors

Errors are JSON with a `detail` field. All access checks run before any provider is called, so a rejected request costs nothing.

| Status | `detail` or body | Cause |
| --- | --- | --- |
| `401` | `not authenticated` | The credential is missing, malformed, invalid, expired, or revoked. |
| `402` | provider message, plus `provider` | A provider is out of credits. Or a local budget denial, where `detail` is an object describing the limit. |
| `403` | `execution is not permitted` | The key lacks the scope, or you lack permission in the project. |
| `404` | `project is unavailable` or not found | `project_id` names a project you cannot use, or the `request_id` is not in the replay buffer. |
| `409` | `project is archived` | The project is archived. |
| `413` | `request body is too large` | The body exceeds 1 MiB. |
| `422` | validation list, or `project_id is required` | Bad fields, or a sign-in token without `project_id`. |
| `429` | message, with `Retry-After` | A queue is full or timed out, the deadline expired, or a rate limit applies. |
| `500` | message | Every provider that was tried failed (fanout search). |
| `502` | `detail`, `provider`, `code`, `status_code` | An upstream provider failed on search or fetch. |
| `503` | message | Upstream provider unavailable (HTTP 503 or open circuit), or storage/execution service unavailable. Retry later. |
| `504` | `detail`, `code` | Upstream provider timed out, or a `cache_mode: "cached"` miss (`code: "cache_only_miss"`). |

Per-route details are on [POST /search](/api/search/) and [POST /fetch](/api/fetch/). For the difference between `402` and `429` limits, see [Rate limits and budgets](/concepts/limits-and-budgets/).

## Next steps

- [Examples](/api/examples/): curl, Python, and JavaScript.
- [Project API keys](/dashboard/api-keys/): create a key.
