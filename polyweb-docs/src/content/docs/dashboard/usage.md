---
title: Usage
description: See provider call totals and costs, plus project cache hit rates, savings, and cached entries.
---

The **Usage** page is a single unified dashboard showing what your project's calls cost and what the cache answered instead over one shared time window (**24h**, **7d**, **30d** default, **90d**, or **All time** via `?window=`). You need the **View usage** permission. For individual calls, use [Activity and traces](/dashboard/activity/).

![Usage totals by provider with calls and cost](../../../assets/dashboard-usage.png)

## Controls and hero summary

1. Open your project, then open **Usage**.
2. Use the toolbar to pick the shared **time window** (`24h | 7d | 30d | 90d | all`), switch the active **metric** (**Cost**, **Calls**, or **Credits**), narrow usage to a single **provider** (`?provider=`), or **Refresh**.
3. The hero shows the headline figure for the active metric, a ranked **Usage by provider** list with share bars, and an hourly (`24h`) or daily stacked timeline comparing paid upstream usage against what the cache served.
4. **Totals** shows five KPI tiles (**Processed calls**, **Cache hits**, **Live upstream calls**, **Estimated cache savings**, and **Cache speed**), followed by **Spend and traffic** (paid vs estimated avoided spend, L1/L2/live traffic mix, and retrieval tier breakdown). Avoided spend is an estimate derived from provider rates, not an actual invoice reduction; cache metrics also expose `unpriced_hits` (hits whose upstream pricing was unavailable, excluded from `estimated_savings_usd`) and return `hot_queries[*].estimated_savings_usd` as `null` for entries whose pricing is unavailable. Mixed priced + unpriced fan-out hits estimate avoided spend from the known priced legs (lower bound), while windows where all hits are unpriced show a dash (`—`) rather than `$0.00`. Because cache metrics are project-wide, selecting a single provider omits cache figures rather than fabricating per-provider cache numbers.

## Breakdown

Switch **Breakdown** between **Provider**, **Operation**, and **Day** (or **Hour** in the **24h** window). Each view ranks rows by the active metric and shows inline share bars.

| Column | Meaning |
| --- | --- |
| **Provider**, **Operation** | The provider and whether the row counts searches or fetches. |
| **Share** | Percentage share of the active metric (**Cost**, **Calls**, or **Credits**). |
| **Calls** | How many live upstream calls ran. |
| **Cost** | Charges in US dollars: what the provider reported, or an estimate from the catalog price marked **~** (screen readers announce "Estimated"). Shows **Free** for keyless and free calls, including calls the provider reports as covered by its free allowance, and a dash when no price is known. Totals include known costs only. |
| **Billed requests** | Calls counted against a provider's request allowance. Shown only when a provider reports them. |
| **Provider credits** | Credits the provider deducted, in its own unit. Shown only when a provider reports them (separating confirmed `0`-credit calls from `Unknown`/pending metering holds and avoiding duplicate attribution across same-provider retries). |
| **Other units** | Units recorded before unit types were tracked. |
| **Cache hits**, **Est. avoided** | Shown in the **Day** / **Hour** view when cache metrics are available for the selected view. Avoided spend is an estimate from provider rates, not an actual invoice reduction. |

Units never mix: dollars, requests and credits each keep their own column. When more than one row is listed in **Provider** view, a **Total** row sums the calls and each column.

Select **See every call in Activity** (top right) to open the call list.

## Cache operations

Scroll to the lower cache section (`/p/:id/usage?window=30d#usage-cache`; legacy `/p/:id/usage?tab=cache` links scroll here automatically) to inspect and manage [tiered caching](/concepts/caching/) for this project. Viewing cache analytics requires the `settings.read` project permission, and pinning, deleting, or clearing entries requires `settings.write` (available to project admins and system admins with project access; installation-wide cache models under **Settings → Administration → Models** and the retrieval policy and capacity under **Settings → Administration → Storage** are restricted to system admins with `system.settings.write`).

![Project cache analytics section with volatility categories and cached entries](../../../assets/dashboard-cache.png)

- **Volatility categories**: per-category hit rate, entry counts, storage usage, and per-category clear buttons.
- **Entries explorer**: filter stored entries by query, category, kind, pinned state, or expiry; **Pin** or **Unpin** entries to protect them from capacity eviction; delete individual entries; sweep expired entries; or clear the project's cache (with an optional **Include pinned entries** toggle).

## Questions this answers

To see whether searches cost money, check the **Cost** hero or find the provider's `search` row in **Breakdown → Provider**. To see how much repeat calls saved over the same window, read **Totals**, **Spend and traffic**, and the lower cache section. The provider's remaining allowance isn't here—admins see that in [System administration](/dashboard/system-admin/) (and callers can check it over REST via `GET /budget`).

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| **Usage** is missing from the sidebar | You lack **View usage**. Ask a project admin. |
| "Usage is unavailable" | Select **Retry**. If it persists, check that the API server is running. |
| A call you expect is missing | Totals appear after calls are recorded. Check [Activity and traces](/dashboard/activity/) for the call itself. |
