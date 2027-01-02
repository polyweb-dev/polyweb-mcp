---
title: Activity and traces
description: Read every recorded search and fetch call for a project and open one trace for the details.
---

Every `search` and `fetch` call—from the dashboard, the REST API, the `polyweb` CLI, or an MCP client—is recorded as a trace. The **Activity** page lists them, newest first. You need the **View activity** permission (`traces.read`).

Reading Activity doesn't create traces. Health checks, the dashboard's own reads and static requests aren't traced either.

![Activity list with search and fetch calls across providers](../../../assets/dashboard-activity.png)

## Find a call

The table has the columns **Time**, **Operation**, **Provider**, **Status**, **Latency** and **Results**.

1. Open your project, then open **Activity**.
2. Use the **Operation** filter (**All**, **Search**, **Fetch**) and the **Outcome** filter (**All**, **Success**, **Partial**, **Error**). The filters are kept in the page address.
3. Select **Refresh** to load new calls. Select **Load more** at the bottom for older ones.

**Partial** means a provider failed but another one answered, so the caller still got a result. A row for **All providers** has an arrow: open it to see each provider's attempt.

Every REST and MCP answer carries an `X-Trace-Id` header (32 lowercase hex characters). It matches the `trace_id` of the trace, so you can find the call an agent made.

## Open a trace

Select a row (or **View details**) to open **Trace detail**. It starts with a summary: **Status**, **Provider**, **Total latency**, **Results**, and cache provenance (hit tier, age, volatility category, or mixed cached/live counts) when caching evaluated the call.

![Trace detail with ranked results and result inspector](../../../assets/dashboard-trace-detail.png)

Two views sit below it.

- **Results** shows the **Query** (or **URL**) and the **Ranked results** (including per-item cache badges when applicable). Select a result to inspect it.
- **Timeline** shows each stage of the call with its timing: the request, the route choice, cache lookup, each provider call, parsing and the response. Select a stage to inspect its recorded data, expand **Show raw data** for masked **Request**, **Response**, and **Events** payloads, and view **Technical identifiers**.

A trace with a **Metadata only** tag stored timing only, so there's no query or results to show and the first view is called **Summary**.

Beside the view switch, **Copy link** copies a project-scoped deep link that opens this trace directly on **Activity**, and **Copy JSON** copies the whole trace detail to the clipboard as formatted JSON (showing **Copied** with a check mark on success). For a metadata-only trace, the query and results in the JSON are `null`.

## What gets stored

Each project's trace policy decides how much is kept. **Metadata only** stores timing, provider, outcome, counts and span metadata. **Full requests** also stores the query or URL and the normalized results. The policy is fixed when a request starts, so changing it later doesn't affect a call already running. Secrets, API keys and cookies are never stored. Requests targeting or eligible for **ScrapeCreators** always enforce capture-time metadata-only privacy regardless of project policy, so raw queries, URLs, cursors, payloads, keys, and balances are never persisted or exposed in trace details.

Trace content is kept in the Polyweb database and is sensitive. It stays until the project's retention setting deletes it. Change both settings under [Project settings and caching](/dashboard/project/).

To turn tracing off for the whole installation, set `POLYWEB_OTEL_PROCESSOR=none` and restart. Then calls get no `X-Trace-Id` header and Activity stays empty. The default is `database`. See [Configuration](/setup/configuration/).

## Read traces over REST

The dashboard uses two routes you can call yourself with a signed-in user's access token. Project API keys don't work here.

```bash
curl http://localhost:8001/api/v1/projects/PROJECT_ID/traces \
  -H "Authorization: Bearer ACCESS_TOKEN"
```

```bash
curl http://localhost:8001/api/v1/projects/PROJECT_ID/traces/TRACE_ID \
  -H "Authorization: Bearer ACCESS_TOKEN"
```

The list accepts `limit`, `operation` (`search` or `fetch`), `outcome` and `cursor`. A trace from another project returns `404`.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| "No traces recorded yet" | Run a search or fetch in the [Playground](/dashboard/playground/). |
| "No traces match these filters" | Set both filters to **All**. |
| **Activity** is missing from the sidebar | You lack **View activity**. Ask a project admin. |
| No `X-Trace-Id` header | Tracing is off. Set `POLYWEB_OTEL_PROCESSOR=database` and restart. |

## Next steps

- See totals per provider in [Usage](/dashboard/usage/).
