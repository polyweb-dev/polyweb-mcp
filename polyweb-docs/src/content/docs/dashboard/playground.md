---
title: Playground
description: Run search and fetch by hand through a project's providers and inspect the result.
---

The Playground sends real `search` and `fetch` calls through your project's providers, so you can try a query before you write code. The calls cost what they cost and show up in [Activity and traces](/dashboard/activity/). Search needs the **Run searches** permission and fetch needs **Fetch pages**. A tab you can't use stays visible but disabled.

If the project has no provider set up, the page says "No provider is set up for this project" and links to **Set up providers**. See [Project providers](/dashboard/project-providers/).

## Run a search

1. Open your project, then open **Playground**. The **Search** tab is selected.
2. Type a query in **Search the web**, or select one of the **Suggestions**.
3. Pick a **Provider**: **Auto** (routing decides), **All providers** (every provider, fused into one list), or one named provider.
4. Choose a **Cache** mode: **Auto** (read/write cache), **Live** (bypass cache), or **Cached** (cache-only; returns an error on miss).
5. Set **Results**, from 1 to 100. The default is 6.
6. Select **Search**.

![Playground search results with provider, latency and cost](../../../assets/dashboard-playground-search.png)

The bar above the results shows **Latency**, **Cost** (or **Saved** when served from cache), **Resolved by** (or **Originally from** on cache hits), **Source** (cache tier badge such as Exact, Semantic, BM25, Hybrid, URL, Miss, Bypass, or mixed cached/live counts), **Age** (for cached answers), and **Fell back from** when routing recovered from an earlier provider failure. **Returned results** lists each hit with its title, URL and snippet. Select a result to open it in the inspector beside the list.

Below the inspector, the **Execution waterfall** shows which providers ran, how long each took and whether each succeeded, failed, was rate limited or was skipped. The waterfall animates on each new search (respecting reduced-motion preferences).

**View details** opens the trace of this search in a popup. It is the same trace detail you see in [Activity and traces](/dashboard/activity/): the query, the summary, each provider attempt and the timeline. The copy icon (**Copy JSON**) in the popup copies the trace detail to the clipboard as formatted JSON. You need permission to read the project's Activity. If the project's trace policy keeps metadata only, the popup says that the query and results were not stored. If tracing is off, the popup says that no trace was recorded for this request. If the trace was deleted by retention, or belongs to another project, the popup says that the trace is not available in this project. A result kept from before this feature has no trace link; run the search again to see its details.

## Fetch a page

1. Select the **Fetch** tab.
2. Paste a page address into **URL to fetch**.
3. Pick a **Provider**, or leave **Auto**, and choose a **Cache** mode (**Auto**, **Live**, or **Cached**).
4. Select **Fetch**.

![Playground fetch tab with document metadata and parsed markdown](../../../assets/dashboard-playground-fetch.png)

The left panel shows **Document metadata**: the title, **Source URL**, **Provider** (plus cache provenance when served from cache), **Content length**, and **Latency**, along with the fetch **Execution waterfall** when fallback occurred. The right panel shows the **Parsed markdown**, with a **Copy markdown** button. Fetch takes one URL per call.

You can also fetch from a search: each result has a fetch icon ("Fetch this page") that runs a fetch for that URL.

## Things to know

Your query, URL and last results are kept per project, so they survive switching pages and reloading. Switching projects starts clean. A request that is running keeps going if you open another page.

If a search or fetch fails, the page shows a short explanation (blocked site, timeout, out of credits, cache-only miss, or no readable content) with the provider's message underneath and permission-gated fix links directly to **Providers**, **Provider keys**, or **Quotas** where relevant.

When **ScrapeCreators** is selected (or when fetching a supported social/creator URL with ScrapeCreators enabled), the Playground exposes operation-aware platform/resource selectors across all 40 Search routes and 164 Fetch routes, pre-dispatch max-credit estimates, continuation cursor controls, and deliberate opt-in guards for multi-credit options. See the [ScrapeCreators guide](/providers/scrapecreators/).

## Next steps

- Find the call you just made in [Activity and traces](/dashboard/activity/).
- Call the same operations from code with the [REST API](/api/overview/), the [CLI](/cli/search-and-fetch/), or the [MCP server](/mcp/connect/).
