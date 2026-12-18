---
title: Usage
description: See provider call totals and costs, plus project cache hit rates, savings, and cached entries.
---

The **Usage** page has two tabs: **Provider totals** (all-time calls and cost per provider and operation) and **Cache** (cache hit rate, savings, latency speedup, and entry explorer). You need the **View usage** permission. For individual calls, use [Activity and traces](/dashboard/activity/).

![Usage totals by provider with calls and cost](../../../assets/dashboard-usage.png)

## Provider totals

1. Open your project, then open **Usage** (defaults to **Provider totals**).
2. Read **Totals by provider**. Each row is one provider and one operation (`search` or `fetch`).

| Column | Meaning |
| --- | --- |
| **Provider**, **Operation** | The provider and whether the row counts searches or fetches. |
| **Calls** | How many calls ran. |
| **Cost** | Charges in US dollars: what the provider reported, or an estimate from the catalog price marked **~** (screen readers announce "Estimated"). Shows **Free** for keyless and free calls, including calls the provider reports as covered by its free allowance, and a dash when no price is known. Totals include known costs only. |
| **Billed requests** | Calls counted against a provider's request allowance. Shown only when a provider reports them. |
| **Provider credits** | Credits the provider deducted, in its own unit. Shown only when a provider reports them. |
| **Other units** | Units recorded before unit types were tracked. |

Units never mix: dollars, requests and credits each keep their own column. When more than one row is listed, a **Total** row sums the calls and each column.

Select **See every call in Activity** (top right) to open the call list.

## Cache

Switch to the **Cache** tab (`/p/:id/usage?tab=cache`) to inspect how [tiered caching](/concepts/caching/) is performing for this project. Viewing cache analytics requires the `settings.read` project permission, and pinning, deleting, or clearing entries requires `settings.write` (available to project admins and system admins with project access; installation-wide cache models under **Settings → Administration → Models** and the retrieval policy and capacity under **Settings → Administration → Storage** are restricted to system admins with `system.settings.write`).

![Project cache analytics tab with hit rate, savings, timeline, tier breakdown, and volatility categories](../../../assets/dashboard-cache.png)

- **Time window**: switch between **24h**, **7d**, and **30d**.
- **Summary metrics**: **Hit rate**, **Estimated savings**, **Cache speed** (cached vs live latency), and **Stored entries**.
- **Breakdowns**: hit timeline chart, tier breakdown (**Exact**, **Semantic**, **BM25**, **Hybrid**, **URL**), and volatility category table with per-category clear buttons.
- **Entries explorer**: filter stored entries by query, category, kind, pinned state, or expiry; **Pin** or **Unpin** entries to protect them from capacity eviction; delete individual entries; or clear the project's cache (with an optional **Include pinned entries** toggle).

## Questions this answers

To see whether searches cost money, find the provider's `search` row on **Provider totals** and read **Cost**. To see how much repeat calls saved, open the **Cache** tab. The provider's remaining allowance isn't here—admins see that in [System administration](/dashboard/system-admin/) (and callers can check it over REST via `GET /budget`).

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| **Usage** is missing from the sidebar | You lack **View usage**. Ask a project admin. |
| "Usage is unavailable" | Select **Retry**. If it persists, check that the API server is running. |
| A call you expect is missing | Totals appear after calls are recorded. Check [Activity and traces](/dashboard/activity/) for the call itself. |
