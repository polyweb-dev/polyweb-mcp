---
title: System administration
description: Manage the installation-wide provider catalog, provider balances and quotas, shared models, storage, and version updates.
---

Five pages under **Settings → Administration** cover the whole installation: **Provider catalog**, **Quotas**, **Models**, **Storage**, and **Updates**. Only users with system access see them. Project members use [Project providers](/dashboard/project-providers/) and [Usage](/dashboard/usage/) instead.

**Models** (`/system/models`) holds the shared embedding, reranker, and volatility classifier models and the query tester. **Storage** (`/system/storage`) holds the SQL database, vector store, and trace export, plus the cache retrieval policy and capacity limits. The former **Cache** page (`/system/cache`) redirects to Storage. See [System cache](/dashboard/system-cache/) for every cache setting.

## Manage the provider catalog

**Provider catalog** (`/system/providers`) opens with the description "Which providers this installation offers, and what happens when one fails. Applies to every project". The table has one row per provider.

| Column | Meaning |
| --- | --- |
| **Provider** | The provider, with **Custom** or **No key needed** tags where they apply. |
| **Endpoint** | The provider's base address. |
| **Cost per call** | Catalog price for search and fetch, with keyless access shown separately. |
| **Health** | The last connection test. |
| **Search**, **Fetch** | Switches for each operation. A dash means the provider doesn't support it. |
| **On** | Master switch. Off removes the provider from every project. |

Turning a switch off takes effect for all projects. Without control-edit access you see the values as plain text.

To test a provider, select the refresh icon in its **Health** cell, review the endpoint and capabilities, and select **Test**. The result shows the status and latency, or the failure message. Opening the dialog doesn't call the provider.

### Set the failure policy

Under the table, **When a provider fails** has two settings.

| Setting | Meaning |
| --- | --- |
| **Fallback** | When on, a failed request tries the next provider in the project's order. When off, each request tries one provider. |
| **Max attempts** | How many providers one request may try, first one included (1 to 10). Shown while Fallback is on. |

Provider keys aren't set here. They live in the vault, under **Settings → Personal → Provider keys**. See [Provider keys and pools](/dashboard/provider-keys/).

## Watch quotas

**Quotas** opens with "Provider balances and allowances across all projects". It has two sections: **Key balances** and **Usage totals**.

![Quotas page with the Key balances table and Usage totals](../../../assets/dashboard-quotas.png)

### Key balances

**Key balances** lists every configured provider and vault key in one table, with no summary cards or progress bars.

| Column | Meaning |
| --- | --- |
| **Provider** | Provider name, optional **Free** tag, and an info icon (`i`) that opens the **Quota details** popover with exact rate counts, reset times, credit notes, and the vendor usage link. Providers with multiple keys can also show an **All keys** summary underneath. |
| **Key** | Vault key label, with a **Disconnected** tag on an unconnected OAuth key. Rows without vault keys show **No key needed** (keyless) or **No keys**. |
| **Balance** | Dollars (`$`) for USD providers (Brave Search, Exa, Parallel, You.com), native counts (`credits` or `requests`) for credit and request providers (Tavily, Firecrawl, ScrapeCreators, Serper, Keenable keyed), or a state label (**Free tier**, **Rate-limited**, **Not set**, **Not checked**, or **Out of credits** after a vendor `402`). ScrapeCreators rows show shared team balance separately from per-key limit lockouts. Captions show **Manual** for manual entries and the freshness time. Hover text shows the source, estimated USD value for credits, notes, and exact timestamp. |
| **Limits** | Percentage remaining (for example `100%`) for daily and hourly request-window providers (Tinyfish, Keenable keyless), with exact request counts and reset time in hover text and the **Quota details** popover. Rate-capped providers show compact ceilings such as `50 req/s` or `100 req/min`. Keyed Tavily rows include an inline **Rate tier** selector (`Development` or `Production`). Rows without published vendor ceilings show **Not published**. |

Each row provides only the controls that apply to that provider and key:

- **Refresh**: polls the vendor balance API for providers that expose one (Tavily, Firecrawl, Parallel with connected OAuth, You.com, ScrapeCreators via `/v1/account/credit-balance`).
- **Set balance**: opens the per-key balance dialog for providers without a balance API (Brave Search, Exa, Serper, Keenable keyed). It also appears on any paid API key that is blocked with **Out of credits** or has a manual balance entry.
- **Connect in Provider keys**: opens **Provider keys** to pair Parallel OAuth balance access.
- Row **`…`** menu:
  - **Set budget**: sets a local USD ceiling with **Search budget (USD)** and, where the provider supports fetch, **Fetch budget (USD)**. Polyweb stops that provider once the local budget is used.
  - **View balance history**: displays earlier balance records.

Brave Search supports search only, so it has no fetch budget or fetch limits. For how rate limits and budgets differ, see [Rate limits and budgets](/concepts/limits-and-budgets/).

### Unblocking a key after adding credits

When a vendor rejects calls with HTTP `402` for lack of funds, Polyweb marks that key as **Out of credits**. Polyweb then stops routing requests to that key. After you add credits with the vendor, unblock the key in **Key balances** through one of two paths:

1. **Automatic and manual vendor refresh** (Tavily, Firecrawl, Parallel with connected OAuth, You.com, ScrapeCreators): select **Refresh** on the key row, or wait for the next automatic vendor sync. When the vendor API reports available funds, Polyweb clears the **Out of credits** block and resumes routing.
2. **Per-key Set balance** (Brave Search, Exa, Serper, Keenable keyed, or immediately after you add credits to a `402`-blocked key on any paid provider):
   1. Select **Set balance** on the blocked key row.
   2. Choose **Balance type**.
   3. Enter **Billing start** and **Billing end** in `YYYY-MM-DD` format. The end date must not precede the start date.
   4. Enter **Allowance** and either **Credits left** or **Balance remaining** from the vendor dashboard.
   5. Select **Save balance**. A positive remaining balance clears the vendor `402` block for that key and resumes routing.

![Set balance dialog for a Brave Search key with billing dates, allowance, and remaining balance](../../../assets/dashboard-quotas-set-balance.png)

### Usage totals

**Usage totals** lists **Provider**, **Searches**, **URLs fetched**, **Cost**, and **p95** (95th-percentile latency) across the whole installation. It reads "No usage recorded yet" until calls happen.

## System updates

**Updates** (`/system/updates`) shows the installed version, git commit SHA, release channel (`stable`, `beta`, `nightly`), and current Alembic database head.

- Inspect available releases and signed release-manifest verification status.
- Review the migration plan card (database migrations and compatibility notes) before upgrading.
- When the host updater sidecar is configured (`POLYWEB_UPDATER_URL` and `POLYWEB_UPDATER_HMAC_SECRET`), trigger digest-pinned upgrades and follow the live progress log directly from the page (or from [`polyweb-admin system update-plan` / `update-start`](/cli/admin/)).

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| **Administration** pages are missing from Settings | Your account has no system access. Ask a system admin. |
| Switches show **On** or **Off** text, not switches | You have read access only. |
| A connection test fails | Check the provider's key in **Provider keys**, then test again. |
| A key stays **Out of credits** after you add vendor credits | Select **Refresh** on that row for providers with a balance API, or select **Set balance** on that key's row and save the updated balance. |
