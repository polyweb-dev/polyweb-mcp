---
title: Dashboard tour
description: Find your way around the Polyweb dashboard, from the project list to each project section.
---

The dashboard is where you set up providers, create project API keys, configure caching, try searches, and review what your agents did. It runs at `http://localhost:3000` in the Docker setup and supports **Dark** (default), **System**, and **Light** themes from the user menu.

## Projects

After you sign in, Polyweb opens the last project you used. If you have none yet, it shows the **Projects** page, which lists every project you belong to with its name, slug, and creation date. Click a row to open that project.

If you see "You are not a member of any project", ask a system admin to add you. System admins also see a **New project** button that opens a dialog. Enter a **Project name** and an optional **First administrator email** (leaving it blank assigns the creator). **Start with free providers** is checked by default—when enabled, creating the project opens **Provider keys** to connect keyless providers and returns you to the new project.

To switch projects later, use the project selector at the top of the sidebar. It keeps you on the same section when you switch.

## The sidebar and navigation

The sidebar switches cleanly between your **Project sidebar** and a dedicated **Settings** area (opened via **Settings** at the bottom of the sidebar, with **Back to project** to return).

### Project sidebar

| Link | Where it goes | Who sees it |
| --- | --- | --- |
| **Overview** | The project summary | Anyone who can read the project |
| **Playground** | Run `search` and `fetch` by hand | Members who can run search or fetch |
| **Activity** | Recorded calls (traces) | Members who can read traces |
| **Usage** | Provider totals and cache analytics | Members who can read usage |
| **Providers** | Which providers serve the project and their order | Members who can read providers |
| **General** | Trace policy and project caching (`/p/:id/settings`) | Members who can read settings |
| **Members** | Who belongs to the project | Members who can read members |
| **API keys** | Project API keys and agent setup snippets | Members who can manage API keys |

### Settings area

| Group | Link | Where it goes | Who sees it |
| --- | --- | --- | --- |
| **Personal** | **Account** | Your sign-in details | Everyone |
| **Personal** | **Provider keys** | Your provider keys and pools (shows an attention dot when a key needs action) | System admins and project admins |
| **Administration** | **Provider catalog** | Installation-wide provider catalog and failure policy | System admins |
| **Administration** | **Quotas** | Per-key balances and quota limits | System admins |
| **Administration** | **Models** | Shared embedding, reranker, and volatility classifier models, plus the query tester | System admins |
| **Administration** | **Storage** | SQL database, vector store, trace export, cache retrieval policy, and capacity | System admins |
| **Administration** | **Updates** | Installed version, release plan, and digest-pinned upgrades | System admins |

If you lack permission for a section, its link is hidden and opening its URL directly is blocked. If a section you expect is missing, ask a project admin for access. See [Projects and roles](/concepts/projects-and-roles/) for how permissions work.

Project pages use the URL shape `/p/PROJECT_ID/SECTION`, for example `/p/PROJECT_ID/api-keys`.

## Command palette and keyboard shortcuts

Press **`Cmd+K`** (macOS) / **`Ctrl+K`** (Linux/Windows) or select **Find** in the sidebar to open the command palette and jump to any project, page, or action.

Press **`?`** anywhere (outside text fields) to open the keyboard shortcuts reference, or use `G` go-to chords: `G` then `O` (Overview), `P` (Playground), `A` (Activity), `U` (Usage), `V` (Providers), `K` (API keys), `H` (All projects), or `S` (Provider keys).

## Project overview

The **Overview** section summarises one project. It shows:

- A **Get started** setup guide that automatically ticks off three milestones (a working provider, your first trace, and an agent-used API key), with **See an example** to preview a sample project and a dismiss button.
- **Budget warnings** whenever any project pool reaches 80% or 100% of its budget, with a **Review limits** link.
- A **Cache savings** headline showing estimated avoided provider spend over the last 30 days (not an actual invoice reduction), provider calls avoided, and cached speed-up, linking straight to the cache section on **Usage**.
- Totals for **Searches**, **Fetches**, and provider cost across all time.
- **Recent activity**, with a **View all activity** link.
- The **Search order** and **Fetch order** of providers, with a link to manage them.

![Project overview with usage totals, recent activity, and provider order](../../../assets/dashboard-home.png)

## Where to go next

New projects need three things before a search works: a provider key, a pool that gives the project access to it, and a project API key for your agent. Work through them in this order.

1. [Add a provider key and pool](/dashboard/provider-keys/)
2. [Check the project's providers](/dashboard/project-providers/)
3. [Create a project API key](/dashboard/api-keys/)

Then try a call in the [Playground](/dashboard/playground/). For account and sign-in details, see [Sign in and account](/dashboard/account/).
