---
title: Rate limits and budgets
description: The difference between rate limits and budgets, and what 402 and 429 mean.
---

Two separate limits can stop a provider call. A rate limit controls how fast you call. A budget controls how much you can spend. They fail differently, so handle them differently.

| | Rate limit | Budget |
| --- | --- | --- |
| Measures | Requests per second or minute | Credits, dollars, or requests per day or month |
| Typical status | `429` with `Retry-After` | `402` |
| What to do | Wait, then retry with backoff | Top up, wait for the reset, or use another provider |
| Retry now? | Yes, after the wait | No |

Keyless tiers, such as Keenable's free tier, have a rate limit and no budget. Paid keys have both.

## Where limits come from

The provider enforces its own limits on your provider key, and Polyweb also checks a local limit before it spends a metered call. Either can reject a request. Polyweb returns a rate rejection as `429` with a `Retry-After` header, and a spent budget or missing access as `402`.

Brave puts both cases inside `429`. A `RATE_LIMITED` code means you went too fast, and `QUOTA_LIMITED` means your credits are gone. A `402` from Tinyfish Search means the account lacks Search access, not that you ran out of money.

When Polyweb itself is busy, it can also answer `429` with `Retry-After`. A failure of the limit store returns `503`, before any provider is called.

The per-provider numbers (rates, budget model, keyless access) are in [Provider reference](/providers/reference/).

## What the errors look like

A rate limit:

```json
{
  "provider": "tinyfish",
  "code": "RATE_LIMIT_EXCEEDED",
  "message": "slow down and retry",
  "retryable": true,
  "status_code": 429
}
```

A spent budget:

```json
{
  "provider": "exa",
  "code": "NO_MORE_CREDITS",
  "message": "team credits are spent",
  "retryable": false,
  "status_code": 402
}
```

Vendor error codes differ by provider. Branch on `status_code` and `retryable` first. Polyweb already falls back to another provider when routing allows it (see [Routing](/concepts/routing/)).

## Watching spend

The cost of a call varies by provider and options, so read `usage.cost_usd` and `usage.cost_source` (`reported` or `estimated`) from the result instead of counting calls. Parallel pool budgets debit at the vendor's reported SKU price, refund vendor `4xx` refusals so refused calls do not burn budgets, and surface insufficient balance as structured `402`.

Callers can inspect remaining project pool USD budgets and provider quota allowances programmatically via `GET /budget` ([REST API overview](/api/overview/#caller-status-and-replay-endpoints)). In the dashboard, [Usage](/dashboard/usage/) totals cost and calls per provider for a project, and system admins see per-key balances and limits across all projects in **Settings → Administration → Quotas → Key balances** (see [System administration](/dashboard/system-admin/)).

## Unblocking a key after a `402`

When a provider rejects a request with HTTP `402` for spent funds, Polyweb marks that key as **Out of credits**. Polyweb then stops routing calls to that key. If you add credits in the vendor console, Polyweb keeps the block until it reads the new balance.

After you add credits with the vendor, open **Settings → Administration → Quotas → Key balances** and use one of two paths:

- **Automatic or manual vendor refresh**: for providers with a balance API (Tavily, Firecrawl, Parallel with connected OAuth, You.com, ScrapeCreators via `GET /v1/account/credit-balance`), select **Refresh** on the key row or wait for the next automatic sync. Polyweb clears the block once the vendor reports positive funds. For ScrapeCreators, per-key `402` (`api_key_credit_limit_exceeded`) isolates only that key without zeroing a shared team pool, while team-wide `402` (`insufficient_credits`) blocks the team until topped up and refreshed.
- **Per-key Set balance**: use this path for providers without a balance API (Brave Search, Exa, Serper, Keenable keyed), or to unblock any `402`-blocked paid key immediately. Select **Set balance** on that key row, enter the new allowance and remaining balance, and select **Save balance**.

See [System administration](/dashboard/system-admin/) for field details and screenshots.

<!-- TODO(owner): LIMITS.md proposes a unified "SC" unit (1 SC-search = 1 standard search call). It is research only and is not in the code, so it is left out here. -->

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `429` on bursts of calls | Rate limit | Wait for `Retry-After`, then retry with backoff |
| `402` | Budget spent or no access | Add credits with the vendor, then unblock the key in **Settings → Administration → Quotas → Key balances** via **Refresh** or **Set balance**, wait for reset, or route to another provider |
| `429` with Brave code `QUOTA_LIMITED` | Brave credits are used up | Add credits. Retrying will not help |
| `402` from Tinyfish Search | Account lacks Search access | Enable Search on the Tinyfish account |
| Fetch rejected for Brave | Brave has no fetch | Route fetch to another provider |
| `503` before a call | Limit store unavailable | Retry later and check the API server logs |

## Next steps

- [Provider reference](/providers/reference/) lists limits per provider.
- [Troubleshooting](/reference/troubleshooting/) covers other common failures.
