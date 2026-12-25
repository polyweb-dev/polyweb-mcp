---
title: Provider keys and pools
description: Add provider keys to the vault and give projects access to them through pools.
---

Polyweb stores your provider keys in an encrypted vault, never in `.env`. A project can only use a key after you share it through a pool. You manage all of this under **Settings → Personal → Provider keys** (`/account/keys`), which system admins and project admins can open.

## How keys, pools, and projects fit together

A **provider key** is a secret you got from a provider such as Tavily or Exa. It belongs to your account.

A **key pool** (pool for short) grants one key to one project for the operations you choose (`search`, `fetch`, or both). A pool also carries a request rate limit and an optional budget. One key can have several pools, one per project.

When a search runs, Polyweb looks at the project's pools to see which providers it may call. If a provider is missing from a project, the break is almost always a missing pool, or a pool that doesn't allow that operation. The [Project providers](/dashboard/project-providers/) page shows the result.

![The Provider keys page listing provider keys and their pools](../../../assets/dashboard-provider-keys.png)

## Add a provider key

Add, edit, rotate, and share forms open as a **side panel** beside the key list (confirmation prompts remain centered).

1. Press **Add key** (or click **Add** on any remaining provider row under **Add a provider key** below the table, where keyless providers carry a **Free tier available** tag).
2. Choose the **Provider**.
3. Enter a **Label** to recognise the key later.
4. Paste the secret into **API key**.
5. Press **Add key** (or **Add key and connect** for Parallel).

Parallel search and fetch calls always use an API key. When adding a Parallel key, an optional **Connect balance** checkbox (checked by default) pairs a balance-only OAuth connection (`balance:read`) in the same flow so Polyweb can refresh live credits. The API key and its balance connection appear together as **one single row** with a balance status tag, and you can connect or disconnect balance later from the row menu.

For **ScrapeCreators**, shared configurations (two or more keys in one project or one key across two or more projects) require linking keys to an explicit account-scoped team pool (**Teams** / `/api/v1/account/vault/teams`) covering both search and fetch so shared team credits and per-key `402` caps are tracked accurately. See the [ScrapeCreators guide](/providers/scrapecreators/#explicit-team-pool-mapping).

Use the header **More actions** menu for bulk workflows: **Free providers for a project** (connect keyless providers in one step) and **Share keys with a project** (create pools for multiple keys at once).

Under **Advanced** you can record what the provider allows for this key:

| Field | Meaning |
| --- | --- |
| **Key limit** | Requests the provider allows for this key. Leave it empty if you don't know. |
| **Rate unit** | **Per second**, **Per minute**, or **Per hour**. |
| **Share spare capacity** | Lets the project limits add up to more than the key limit, so a busy project can use capacity other projects leave idle. |
| **When projects compete** | **Equal split** or **By project limit**. |

Keenable works without a key, so it shows up as "No key needed" in provider lists. You only add a Keenable key for higher limits.

## Share a key with a project (create a pool)

1. Find the key in the table (columns **Provider**, **Key**, **Used by**, **Rate limit**, with `?` help tips).
2. Open the row menu and press **Share with a project**.
3. Pick the **Project**. The list shows only projects where you are the provider owner and that don't yet have this provider.
4. Under **Allowed operations**, tick **Search**, **Fetch**, or both. Providers that don't support an operation say so. Brave, for example, has no Fetch.
5. Set **Request rate** and its **Rate unit**. The default is 60 per minute. To set different limits, turn on **Limit Search and Fetch separately**.
6. To cap spend, turn on **Budget**, enter **Budget (USD)**, and pick a period of day, week, or month. Calls with no known cost don't count toward it.
7. Save the pool.

A project can have one pool per provider. If you try to add a second, you see "This project already uses a key for this provider. Remove it from the project first". If the project limits add up to more than the key limit, the save fails unless **Share spare capacity** is on. See [Rate limits and budgets](/concepts/limits-and-budgets/) for how limits and budgets behave.

## Manage keys and pools

Expand a key row to see its project pools. Each pool has a menu:

| Action | What it does |
| --- | --- |
| **Edit limits** | Change the pool name, operations, rate, or budget. |
| **Copy to another project** | Creates a second pool from the same key for another project. |
| **Assign to project** | Gives a pool that has no project to one. |
| **Remove from project** | Calls stop in that project. The key stays on Provider keys. |
| **Delete limits** | Removes the pool for good: the project stops using the key, and its limits are deleted. |

Each key has its own menu:

| Action | What it does |
| --- | --- |
| **Share with a project** | Create a pool sharing this key with a project. |
| **Rotate key** | Replaces the secret. Every pool that uses the key switches to the new one at once. |
| **Edit key** | Changes the label and the **Advanced** settings. |
| **Connect balance** or **Disconnect balance** | For Parallel keys: pair or remove the `balance:read` OAuth connection. |
| **Delete key** | Deletes the key (disconnecting any paired balance connection first) and all its pools. The confirmation names the projects that lose access. |

Secrets are write-only. Polyweb never shows a stored key again, so rotate it if you lose track of it.

## Permissions

You need to be a system admin or a project admin to open **Provider keys**. You can only share a pool with a project where you are the provider owner. Each project has one provider owner, shown on its **Providers** page.

## Next steps

- [Project providers](/dashboard/project-providers/) shows which providers a project can use and in what order.
- [Providers](/providers/overview/) lists what each provider supports.
