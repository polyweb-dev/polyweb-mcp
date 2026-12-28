---
title: ScrapeCreators guide and operation catalog
description: Full 214-operation inventory, filters, cursors, credit schedules, dual-tier caching, trace privacy, deployment settings, failure semantics, staged rollout playbook, and rollback procedure for ScrapeCreators.
---

ScrapeCreators integrates into Polyweb through the existing `search` (`POST /search`, MCP `search`) and `fetch` (`POST /fetch`, MCP `fetch`) contracts—no new MCP tools, no new access bitmasks, and no hidden multi-call fanout.

ScrapeCreators is **globally enabled by default** (`enable_mask=7`, `ALL_BITS`, matching all nine other providers). Because ScrapeCreators has no keyless tier, existing installations still route zero traffic to it until an administrator adds a vault key and assigns a project pool. Administrators can globally disable it at any time (`enable_mask=6`) via **Settings → Administration → Provider catalog** or `PATCH /api/v1/providers/scrapecreators {"enabled": false}`.

## Pinned OpenAPI inventory summary

| Metric | Pinned value |
| --- | --- |
| OpenAPI snapshot date | `2026-12-20` (`https://docs.scrapecreators.com/openapi.json`) |
| Pinned SHA-256 | `15a3d0c99b0573b8dcf04fa7c2b149f7fdf1a6fb5491902643192d3302469e53` |
| Unique paths / total operations | **211 paths** / **214 operations** across **34 resource groups** (**39 OpenAPI tags**) |
| Enabled primary Search routes | **40** routes across **15** platforms (plus **2** automatic `POST` overflow fallbacks = 42 Search operations) |
| Enabled primary Fetch routes | **164** routes across **30** platforms (plus **1** automatic `POST` overflow fallback = 165 Fetch operations) |
| Excluded internal account operations | **4** operations (`/v1/account/*`; `/v1/account/credit-balance` used internally for 0-credit balance sync) |
| Excluded deferred enrichment operations | **3** operations (`/v1/find-social-profiles`, `/v1/find-creator-emails`, `/v1/detect-age-gender`) |
| Upstream `cache_max_age` eligible operations | **36** total in OpenAPI (**34** enabled Fetch routes + **2** deferred routes) |
| Provider-mock coverage (`polyweb-provider-mock`) | **78** synthetic wire-accurate operations (40/40 Search, 31 representative Fetch, 3/3 `POST` fallbacks, 4/4 internal account, 0/3 deferred) |

Future OpenAPI additions are treated as explicit inventory review (`verify_openapi_snapshot`) and are never activated automatically.

## Request contracts, filters, cursors, and examples

REST `POST /search` and `POST /fetch`, standalone local MCP, and forwarded MCP share identical Pydantic request/response models and error semantics. Unknown fields are rejected with `422` (`extra="forbid"`) before any vendor I/O.

### Deterministic pinned Search (Google & social/ad/commerce)

Default Search dispatches `GET /v1/google/search` (pages `1..11`; page `12` is rejected locally before I/O). Pass `providerOptions.scrapecreators.platform` and `resource` to select any of the 40 Search routes. All 12 vendor pagination parameters (`cursor`, `page`, `after`, `continuationToken`, `paginationToken`, `pageToken`, etc.) are normalized behind a single `cursor` input and `provider_metadata.next_cursor` output (omitted at terminal pages).

```json
{
  "query": "developer infrastructure",
  "country_code": "US",
  "limit": 10,
  "routing": {
    "mode": "require",
    "providers": ["scrapecreators"],
    "allow_fallback": false
  },
  "providerOptions": {
    "scrapecreators": {
      "platform": "google",
      "date_posted": "last-month",
      "cursor": "2"
    }
  },
  "cache_mode": "auto"
}
```

```json
{
  "query": "infrastructure",
  "routing": {
    "mode": "require",
    "providers": ["scrapecreators"],
    "allow_fallback": false
  },
  "providerOptions": {
    "scrapecreators": {
      "platform": "linkedin",
      "resource": "jobs",
      "date_posted": "last-week"
    }
  }
}
```

Over MCP (`search` / `fetch`), wrap the exact same JSON object inside `{"request": { ... }}`.

### Deterministic single-URL Fetch and sub-resources

Each Fetch call executes **strictly one** logical upstream endpoint (no ID-lookup chaining, no auto-paging, no synthesis). Supported URLs across 30 platforms route deterministically by host and path; URL-anchored sub-views select via `providerOptions.scrapecreators.resource` (`profile`, `basic_profile`, `posts`, `videos`, `reels`, `comments`, `comment_replies`, `transcript`, `sponsors`, `live`, `audience`, etc.).

```json
{
  "url": "https://x.com/example",
  "routing": {
    "mode": "require",
    "providers": ["scrapecreators"],
    "allow_fallback": false
  },
  "providerOptions": {
    "scrapecreators": {
      "resource": "profile"
    }
  }
}
```

Multi-credit example (requires project admin opt-in `scrapecreators_multi_credit_enabled=true` and `scrapecreators_max_credits_per_call >= 15`):

```json
{
  "url": "https://www.instagram.com/p/EXAMPLE/",
  "routing": {
    "mode": "require",
    "providers": ["scrapecreators"],
    "allow_fallback": false
  },
  "providerOptions": {
    "scrapecreators": {
      "resource": "comments",
      "include_replies": true
    }
  }
}
```

### Automatic GET-to-POST overflow fallbacks

Only three endpoints switch automatically from `GET` to JSON `POST` when the cursor/query payload exceeds **8,192 bytes**:

- `POST /v1/facebook/adLibrary/search/ads`
- `POST /v1/facebook/adLibrary/company/ads`
- `POST /v1/reddit/post/comments`

All other routes reject oversized GET requests rather than issuing unsupported `POST` calls.

### Routing lock and fallback preservation

- Explicit Fetch `providerOptions.scrapecreators` fields (other than `cache_max_age`) and any non-Google Search platform, sub-resource, cursor, or filter lock the request to `scrapecreators` so Polyweb never silently reroutes to unrelated web providers or mixes cursors across providers.
- Pinned `routing: {"mode": "require", "providers": ["scrapecreators"], "allow_fallback": false}` bypasses classifier overhead completely while still enforcing permissions, project cost ceilings, and capacity admission.
- `routing.mode="auto"` filters out incompatible URLs/options before ranking and **never** automatically selects paid multi-credit options (`> 1` credit).
- Compatible `fanout` Search (plain Google queries) preserves per-provider attribution in `participating_providers` and `waterfall`.

## Exclusions and fail-closed cost guardrails

1. **4 internal account operations** (`GET /v1/account/credit-balance`, `/v1/account/get-api-usage`, `/v1/account/get-daily-usage-count`, `/v1/account/get-most-used-routes`) are excluded from public Search/Fetch routing. Only `/v1/account/credit-balance` is called internally for 0-credit authoritative balance sync.
2. **3 deferred enrichment operations** (`GET /v1/find-social-profiles`, `/v1/find-creator-emails`, `/v1/detect-age-gender`) are rejected locally before vendor I/O and deferred to future multi-hop Answers workflows.
3. **Unbounded paid AI transcription (`allow_long_transcription=true`):** Paid AI transcription bills `10 × ceil(duration_seconds / 60)` credits (e.g., 60 s = 10 credits, 177 s = 30 credits). Polyweb requires both project-admin opt-in (`scrapecreators_paid_transcript_enabled=true`, `scrapecreators_multi_credit_enabled=true`, `scrapecreators_max_credits_per_call >= 10`) **and** an enforceable upstream duration cap. Because caller-supplied durations cannot establish an upstream ceiling, `allow_long_transcription=true` fails closed before vendor I/O with `422 budget_price_unknown`. Native-caption transcript routes (1 credit) remain available through Fetch.
4. **URL query smuggling guard:** Supplying `download_media`, `include_replies`, `get_ad_details`, or `allow_long_transcription` inside the Fetch target URL's query string is rejected fail-closed with `403 policy_denied` (`url_multiplier_bypass_denied`).

## Credit schedule, team pools, and settlement

ScrapeCreators uses **prepaid, non-expiring native credits** (`UnitKind.CREDIT`, `reset_rule="none"`). Native credits are authoritative; USD figures are exact decimal display estimates (`$0.00188/credit` Freelance default, `$0.000994/credit` Business, or an operator-configured Enterprise rate).

| Charge tier | Credits | Routes / conditions |
| --- | --- | --- |
| Free / 0-credit | `0` | `GET /v1/account/credit-balance`, confirmed upstream cache hits (`cached: true` + `credits_charged: 0`), confirmed 4xx/5xx failures, empty Instagram comments (`credits_charged: 0`, distinct from cache hit) |
| Standard | `1` | All standard Search and Fetch routes, native-caption transcripts |
| Media download | `10` | `download_media=true` on `instagram.post`, `tiktok.video`, `truthsocial.post` |
| Replies expansion | `15` | `include_replies=true` on `instagram.comments` (`GET /v2/instagram/post/comments`) |
| Company ad details | `25` | `get_ad_details=true` on `google.search.company_ads` (`GET /v1/google/company/ads`) |
| Audience insights | `26` | `tiktok.audience` (`GET /v1/tiktok/user/audience`) |
| Paid AI transcription | `10 × ceil(s / 60)` | Blocked fail-closed (`422 budget_price_unknown`) without an enforceable upstream duration cap |

### Explicit team pool mapping

Whenever a project binds two or more ScrapeCreators keys or a single key serves two or more active projects, Polyweb **fails closed (`422 team_pool_mapping_required`)** until a system admin maps the credentials to an explicit account-scoped team pool (`UpstreamScope.ACCOUNT`, `POST /api/v1/account/vault/teams` + `PUT /api/v1/account/vault/keys/{key_id}/team`) covering both `search` and `fetch`. Polyweb never infers team identity from observed credit balances.

### Project cost controls (admin-only)

Configured per project under **General → Settings** (or via `PUT /api/v1/projects/{project_id}/settings`):

| Setting | Default | Bounds / rules |
| --- | --- | --- |
| `execution.scrapecreators_max_credits_per_call` | `1` | `1..100`; blocks any route whose worst-case reservation exceeds this cap (`403 policy_denied`) |
| `execution.scrapecreators_multi_credit_enabled` | `false` | Must be `true` (with `max_credits_per_call >= 2`) before any `> 1`-credit route is allowed |
| `execution.scrapecreators_paid_transcript_enabled` | `false` | Requires `multi_credit_enabled=true` and `max_credits_per_call >= 10` (unbounded AI still blocked fail-closed) |
| `execution.scrapecreators_upstream_cache_enabled` | `false` | Admin opt-in allowing Polyweb to send `cache_max_age` on the 34 eligible Fetch routes |
| `execution.scrapecreators_fetch_cache_ttl_seconds` | `604800` (7 d) | `0..2592000` (up to 30 d) ScrapeCreators-specific Fetch cache TTL cap; unrelated providers keep `fetch_cache_ttl_seconds` |

## Telemetry and trace policy

ScrapeCreators follows the project's **Trace policy → Payload detail** setting (`Full requests` or `Metadata only`) and per-request `zero_data_retention` rules identically to all other providers:

- **Secrets & billing strictly stripped:** API keys (`x-api-key`, `sc_*`), auth headers, cookies, passwords, tokens, vault credentials, and raw vendor balance/diagnostic fields (`creditCount`, `credits_remaining`) are always stripped from `trace_spans`, trace API responses, logs, and replay storage.
- **Full vs metadata-only capture:** Under `Full requests`, public queries, URLs, normalized Markdown/results, `get_result` replay entries, and project-scoped cache entry labels remain auditable. Under `Metadata only` or `zero_data_retention: true`, request and response payloads are suppressed at capture and export time and excluded from `get_result` replay.
- **Usage & cache analytics:** Distinguishes confirmed `0`-credit calls from `Unknown` / `pending` metering holds, separates local cache savings from upstream (`L4`) cache savings with zero double-counting, and reports same-provider retries without duplicating cost attribution.

## Dual-tier caching and upstream freshness buckets

ScrapeCreators caching is **strictly project-scoped** (`project:<account_id>:<project_id>`)—never shared across accounts or projects—and canonicalizes platform URL aliases (e.g., `twitter.com` → `x.com`, `youtu.be` → `www.youtube.com/watch?v=`, `old.reddit.com` → `www.reddit.com`) while keeping route ID, options, cursor, geo/country, and authorized binding identity in the cache key.

- **L2 semantic guard:** Disabled automatically for paginated, geo/language-filtered, or non-Google/filtered ScrapeCreators searches.
- **SEC-06 structured content verification:** HTML soft-block regexes are relaxed only for validated structured ScrapeCreators responses so legitimate social posts mentioning CAPTCHA or Cloudflare are preserved while secret-bearing payloads remain rejected.
- **Route volatility defaults** (capped by `scrapecreators_fetch_cache_ttl_seconds` and `cache_enabled`):

| Volatility | Default TTL | Route examples |
| --- | --- | --- |
| `realtime` | `0` (never cached) | Livestreams, trending feeds |
| `search` | Up to `900 s` (15 m) | Search discovery routes (further tightened by recency/sort filters) |
| `feed` | Up to `1,800 s` (30 m) | Channel videos, profile feeds, playlists |
| `comments` | Up to `3,600 s` (1 h) | Post/video comments and replies |
| `profile` | Up to `86,400 s` (1 d) | Profiles, channels, companies, subreddits |
| `post` | Up to `259,200 s` (3 d) | Individual posts, tweets, videos, pins, ads |
| `link_in_bio` | Up to `604,800 s` (7 d) | Linktree, Komi, Pillar, Lnk.Bio, Link.me |
| `transcript` | Up to `2,592,000 s` (30 d) | Single-source video/clip transcripts |

### Upstream `cache_max_age` bucket selection (`L4`)

Only when `cache_mode="auto"`, `download_media=false`, `scrapecreators_upstream_cache_enabled=true`, and the route is one of the **34 enabled cacheable Fetch routes**:

1. Compute freshness budget: `effective_ttl` if caller `cache_max_age` is absent, else `min(effective_ttl, caller_max_age)` (preserving explicit `0`).
2. Select the largest bucket in `{30d, 14d, 7d, 3d, 1d}` that is `<= budget`; omit `cache_max_age` when budget `< 1d` (e.g., `0` or `12h` → omit; `5d` → `3d`; `10d` → `7d`; `20d` → `14d`; `30d` → `30d`).
3. On a confirmed upstream hit (`cached: true` **and** `credits_charged: 0`), Polyweb refunds 100% of reserved credits/micros, stamps `cache.tier="upstream"`, and anchors local `created_at` and `expires_at` strictly to upstream `cached_at` so a week-old response never receives a fresh week on re-cache. Missing, malformed, stale, or future `cached_at` timestamps are never stored locally and never trigger a paid replay.
4. `cache_mode="live"` bypasses local and upstream cache reads; `cache_mode="cached"` is strictly local and never issues vendor I/O or quota probes.
5. **Vendor-side storage note:** Omitting `cache_max_age` stops Polyweb from requesting cached reads, but does not disable ScrapeCreators' own team-side storage behavior; manage vendor retention in your ScrapeCreators account settings.

## Failure, retry, and settlement semantics

| Scenario | Behavior | Cost / settlement |
| --- | --- | --- |
| `400` / `404` | No unchanged retry; `404` with `success: true` normalized cleanly | `0` credits; release hold |
| `401` / `403` | Marks credential/access issue; skips credential | `0` credits; release hold |
| `402 api_key_credit_limit_exceeded` | Disables **only** that key generation; permits authorized sibling failover without zeroing team balance | `0` credits; release hold |
| `402 insufficient_credits` (team) | Zeroes shared team balance and skips team siblings; only an independently funded team may take over | `0` credits; release hold |
| Unknown `402` | No retry; refresh scope separately | `0` credits; release hold |
| `429` | Cooldown honoring `Retry-After`; skips pool | `0` credits; release hold |
| `500` / `503` | At most **1** retry within deadline honoring `Retry-After` (never shortened); re-reserves per physical send | `0` credits on failure; single charge if retry returns `200` |
| Proven pre-send transport failure | Releases reservation; may skip provider | `0` credits; release hold |
| Post-send timeout, disconnect, or cancellation | **Zero** duplicate retry or fallback; transitions reservation to durable `pending` in `dispatch_settlements` across restarts | Hold preserved until reconciled with trustworthy evidence (`vendor_receipt` or `vendor_refund_confirmed`; balance/count heuristics rejected) |
| Invalid `2xx` with valid `credits_charged` | Settles actual charge and returns safe `502`/`invalid_response` error | Actual `credits_charged` settled once |
| `2xx` with missing/malformed `credits_charged` | Keeps conservative hold as `pending` and records billing gap | Held until reconciled |
| Observed `credits_charged` > reserved ceiling | Records actual charge, logs alert, and automatically suspends the route in `provider_route_suspensions` (`503 route_suspended`) until cleared by an admin | Actual settled; route suspended fail-closed |

## Deployment settings, dev stack, and CI

- **Default enablement & kill switch:** `default_enable_mask(ProviderName.SCRAPECREATORS) == 7` (`ALL_BITS`, globally enabled by default; requires a vault key and assigned project pool before routing any traffic). Flip `{"enabled": false}` (`enable_mask=6`) at any time to halt all ScrapeCreators calls fail-closed.
- **Concurrency:** `POLYWEB_SCRAPECREATORS_MAX_CONCURRENCY` (default `16`, authority ceiling `499`) enforces one authority-wide slot pool across Search, Fetch, health probes, balance syncs, and retries. Queue cancellation releases slots immediately.
- **Dev stack safety:** `docker/dev/compose.yaml` blanks `POLYWEB_SCRAPECREATORS_API_KEY` and routes `api.scrapecreators.com` to `polyweb-provider-mock` (`scripts/linux/stack.sh dev up`). Never run automated proofs against `npd`/`pd` or real paid keys.
- **Woodpecker CI workflows:** Full release verification runs `api-unit`, `api-integration`, `api-bdd`, `api-latency`, `provider-mock`, `formal-tla`, `ui-quality`, `ui-bdd`, `ui-bombadil` (Wave 1), followed by `code-quality-crap` (Wave 2).

## Staged rollout playbook

Advance one stage at a time and expand each risk axis independently:

1. **Stage 0 — Install ready (no key/pool assigned, or optionally disabled with `enable_mask=6`):** Without a ScrapeCreators vault key and project pool (or while globally disabled with `enable_mask=6`), existing providers route normally with zero regression and ScrapeCreators requests return `503` with `0` upstream calls.
2. **Stage 1 — Dev mock proof:** Verify REST, standalone local MCP, forwarded MCP, and desktop Playground/Quotas/Usage/Activity flows on the isolated `dev` stack against `polyweb-provider-mock` with fake keys (never paid calls).
3. **Stage 2 — Pilot project with deterministic pins & 1-credit ceiling:**
   - Add ScrapeCreators key(s) in **Provider keys**, link shared keys to an explicit account-scoped team (`POST /api/v1/account/vault/teams`), and run **Refresh** (`GET /v1/account/credit-balance`) to confirm starting credits.
   - Keep pilot project at defaults (`scrapecreators_max_credits_per_call=1`, `scrapecreators_multi_credit_enabled=false`, `scrapecreators_upstream_cache_enabled=false`).
   - Verify ScrapeCreators is globally enabled in **Settings → Administration → Provider catalog** (`enable_mask=7`, the default) and bind only the pilot project.
   - Run pinned `routing: {"mode": "require", "providers": ["scrapecreators"], "allow_fallback": false}` 1-credit Search/Fetch calls.
   - **Reconciliation gate:** Confirm `0` unexplained credit debit (`initial - charged == remaining`), `0` duplicate settlements in `dispatch_settlements`, `0` secret/payload leakage in `trace_spans` or `get_result`, and `0` routing regressions on other providers.
4. **Stage 3 — Independently expand eligible routes:** Only when needed for a project, raise `scrapecreators_multi_credit_enabled=true` and `scrapecreators_max_credits_per_call` (e.g., `10`, `15`, `25`, or `26`) in **Project → General → Settings** and re-verify settlement reconciliation.
5. **Stage 4 — Independently enable upstream caching:** Opt in via `scrapecreators_upstream_cache_enabled=true` (and optional `scrapecreators_fetch_cache_ttl_seconds`) and verify `cache.tier="upstream"`, `credits_charged=0`, 100% micro/credit refund, and origin timestamp preservation.
6. **Stage 5 — Independently enable automatic routing:** Add ScrapeCreators to the project's **Provider order** for `auto` routing; verify `auto` selects only compatible 1-credit routes and never auto-selects paid multipliers.

## Rollback procedure

Execute in order to stop all ScrapeCreators traffic cleanly **without erasing accounting history**:

1. **Stop new dispatch (and automatic probes):** Disable ScrapeCreators globally via **Settings → Administration → Provider catalog** or `PATCH /api/v1/providers/scrapecreators` with `{"enabled": false}` (restores `enable_mask=6`). All new REST, local MCP, and forwarded MCP calls—including `cache_mode="cached"`—immediately fail closed with `0` vendor calls, halting post-execution quota probes as well.
2. **Halt manual probes (if required for incident/key containment):** Revoke the affected ScrapeCreators vault key(s) via `DELETE /api/v1/account/vault/keys/{key_id}`. Credential revocation soft-marks the credential `deleted` and tombstones its secret slot so `/limits/sync`, `/limits/keys/{id}/sync`, and `/test` perform `0` outbound HTTP calls while keeping the credential row intact for accounting joins.
3. **Drain in-flight attempts:** Wait up to one outer route deadline (`45 s` standard; `100 s` transcript) for already-admitted requests to finish (`settled` or `released`) or transition to `pending` in `dispatch_settlements`.
4. **Reconcile pending charges:** Inspect open rows (`SettlementService.list_pending(provider="scrapecreators")`) and resolve each strictly with trustworthy evidence (`vendor_receipt` or `vendor_refund_confirmed`) via `SettlementService.reconcile_pending(...)`. Never infer settlement from result counts or balance deltas alone.
5. **Invalidate affected ScrapeCreators cache entries:** List project entries (`GET /api/v1/projects/{project_id}/cache/entries`) and delete entries where `provider == "scrapecreators"` via `DELETE /api/v1/projects/{project_id}/cache/entries/{entry_id}?kind=<kind>` (or clear the project cache via **Usage → Cached entries** / `DELETE /api/v1/projects/{project_id}/cache?include_pinned=true`).
6. **Verify accounting history is intact:** Confirm `polyweb.db` retains every `usage_events`, `dispatch_settlements`, and `quota_snapshots` record for audit and billing reconciliation (`polyweb-cache.db` invalidation never touches `polyweb.db`).

## Complete 214-operation inventory

Every operation below is reconciled automatically against `src/polyweb/models/scrapecreators/inventory.py`, the UI Playground catalog (`scrapecreatorsCatalogData.json`), and `polyweb-provider-mock` (`tests/unit/models/test_scrapecreators_reconciliation.py`).

### Search routes (40 primary routes across 15 platforms)

| Route ID | Platform | Resource | Operation | Pricing | Cursor | `cache_max_age` | Mock |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `apple_music.search.search` | `apple_music` | `search` | `GET /v1/apple-music/search` | 1 cr | none | no | yes |
| `cosmos.search.search` | `cosmos` | `search` | `GET /v1/cosmos/search` | 1 cr | cursor | no | yes |
| `facebook.search.ad_companies` | `facebook` | `ad_companies` | `GET /v1/facebook/adLibrary/search/companies` | 1 cr | none | no | yes |
| `facebook.search.ad_company_ads` | `facebook` | `ad_company_ads` | `GET /v1/facebook/adLibrary/company/ads` | 1 cr | cursor (POST >8 KiB) | no | yes |
| `facebook.search.ad_library` | `facebook` | `ad_library` | `GET /v1/facebook/adLibrary/search/ads` | 1 cr | cursor (POST >8 KiB) | no | yes |
| `facebook.search.events` | `facebook` | `events` | `GET /v1/facebook/events/search` | 1 cr | cursor | no | yes |
| `facebook.search.marketplace` | `facebook` | `marketplace` | `GET /v1/facebook/marketplace/search` | 1 cr | cursor | no | yes |
| `facebook.search.marketplace_locations` | `facebook` | `marketplace_locations` | `GET /v1/facebook/marketplace/location/search` | 1 cr | none | no | yes |
| `facebook.search.videos` | `facebook` | `videos` | `GET /v1/facebook/search/videos` | 1 cr | cursor | no | yes |
| `flickr.search.search` | `flickr` | `search` | `GET /v1/flickr/search` | 1 cr | cursor | no | yes |
| `google.search.ad_advertisers` | `google` | `ad_advertisers` | `GET /v1/google/adLibrary/advertisers/search` | 1 cr | none | no | yes |
| `google.search.company_ads` | `google` | `company_ads` | `GET /v1/google/company/ads` | 1 cr; `get_ad_details`=25 cr | cursor | no | yes |
| `google.search.search` | `google` | `search` | `GET /v1/google/search` | 1 cr | page / page (1..11) | no | yes |
| `instagram.search.hashtag` | `instagram` | `hashtag` | `GET /v1/instagram/search/hashtag` | 1 cr | cursor | no | yes |
| `instagram.search.popular` | `instagram` | `popular` | `GET /v1/instagram/search/popular` | 1 cr | cursor | no | yes |
| `instagram.search.profiles` | `instagram` | `profiles` | `GET /v1/instagram/search/profiles` | 1 cr | none | no | yes |
| `instagram.search.reels` | `instagram` | `reels` | `GET /v2/instagram/reels/search` | 1 cr | page / page (1..11) | no | yes |
| `instagram.search.search` | `instagram` | `search` | `GET /v1/instagram/search` | 1 cr | none | no | yes |
| `linkedin.search.ads` | `linkedin` | `ads` | `GET /v1/linkedin/ads/search` | 1 cr | paginationToken | no | yes |
| `linkedin.search.jobs` | `linkedin` | `jobs` | `GET /v1/linkedin/search/jobs` | 1 cr | cursor | no | yes |
| `linkedin.search.posts` | `linkedin` | `posts` | `GET /v1/linkedin/search/posts` | 1 cr | cursor | no | yes |
| `pinterest.search.search` | `pinterest` | `search` | `GET /v1/pinterest/search` | 1 cr | cursor | no | yes |
| `reddit.search.search` | `reddit` | `search` | `GET /v1/reddit/search` | 1 cr | after | no | yes |
| `reddit.search.subreddit` | `reddit` | `subreddit` | `GET /v1/reddit/subreddit/search` | 1 cr | cursor | no | yes |
| `rumble.search.search` | `rumble` | `search` | `GET /v1/rumble/search` | 1 cr | cursor | no | yes |
| `spotify.search.search` | `spotify` | `search` | `GET /v1/spotify/search` | 1 cr | none | no | yes |
| `threads.search.search` | `threads` | `search` | `GET /v1/threads/search` | 1 cr | none | no | yes |
| `threads.search.users` | `threads` | `users` | `GET /v1/threads/search/users` | 1 cr | none | no | yes |
| `tiktok.ad_library.search` | `tiktok` | `ad_library` | `GET /v1/tiktok/ad-library/search` | 1 cr | cursor | no | yes |
| `tiktok.search.hashtag` | `tiktok` | `hashtag` | `GET /v1/tiktok/search/hashtag` | 1 cr | cursor | no | yes |
| `tiktok.search.keyword` | `tiktok` | `keyword` | `GET /v1/tiktok/search/keyword` | 1 cr | cursor | no | yes |
| `tiktok.search.shop` | `tiktok` | `shop` | `GET /v1/tiktok/shop/search` | 1 cr | page / page | no | yes |
| `tiktok.search.suggestions` | `tiktok` | `suggestions` | `GET /v1/tiktok/search/suggestions` | 1 cr | none | no | yes |
| `tiktok.search.top` | `tiktok` | `top` | `GET /v1/tiktok/search/top` | 1 cr | cursor | no | yes |
| `tiktok.search.users` | `tiktok` | `users` | `GET /v1/tiktok/search/users` | 1 cr | cursor | no | yes |
| `twitter.search.posts` | `twitter` | `posts` | `GET /v1/twitter/search/posts` | 1 cr | cursor | no | yes |
| `youtube.search.channel` | `youtube` | `channel` | `GET /v1/youtube/channel/search` | 1 cr | continuationToken | no | yes |
| `youtube.search.hashtag` | `youtube` | `hashtag` | `GET /v1/youtube/search/hashtag` | 1 cr | continuationToken | no | yes |
| `youtube.search.search` | `youtube` | `search` | `GET /v1/youtube/search` | 1 cr | continuationToken | no | yes |
| `youtube.search.typeahead` | `youtube` | `typeahead` | `GET /v1/youtube/search/typeahead` | 1 cr | none | no | yes |

### Fetch routes (164 primary routes across 30 platforms)

| Route ID | Platform | Resource | Operation | Pricing | Volatility | Cursor | `cache_max_age` | Mock |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `amazon.shop` | `amazon` | `shop` | `GET /v1/amazon/shop` | 1 cr | `feed` | pageToken | no | yes |
| `apple_music.album` | `apple_music` | `album` | `GET /v1/apple-music/album` | 1 cr | `post` | none | no | unit |
| `apple_music.artist` | `apple_music` | `artist` | `GET /v1/apple-music/artist` | 1 cr | `profile` | none | no | unit |
| `apple_music.track` | `apple_music` | `track` | `GET /v1/apple-music/track` | 1 cr | `post` | none | no | unit |
| `bluesky.post` | `bluesky` | `post` | `GET /v1/bluesky/post` | 1 cr | `post` | none | no | unit |
| `bluesky.posts` | `bluesky` | `posts` | `GET /v1/bluesky/user/posts` | 1 cr | `feed` | none | no | unit |
| `bluesky.profile` | `bluesky` | `profile` | `GET /v1/bluesky/profile` | 1 cr | `profile` | none | no | unit |
| `cosmos.cluster` | `cosmos` | `cluster` | `GET /v1/cosmos/cluster` | 1 cr | `feed` | none | no | unit |
| `cosmos.cluster_posts` | `cosmos` | `cluster_posts` | `GET /v1/cosmos/cluster/posts` | 1 cr | `feed` | cursor | no | unit |
| `cosmos.clusters` | `cosmos` | `clusters` | `GET /v1/cosmos/user/clusters` | 1 cr | `feed` | cursor | no | unit |
| `cosmos.post` | `cosmos` | `post` | `GET /v1/cosmos/post` | 1 cr | `post` | none | no | unit |
| `cosmos.posts` | `cosmos` | `posts` | `GET /v1/cosmos/user/posts` | 1 cr | `feed` | cursor | no | unit |
| `cosmos.profile` | `cosmos` | `profile` | `GET /v1/cosmos/profile` | 1 cr | `profile` | none | no | unit |
| `facebook.ad` | `facebook` | `ad` | `GET /v1/facebook/adLibrary/ad` | 1 cr; AI:short_free_long_paid | `post` | none | yes | yes |
| `facebook.ad_transcript` | `facebook` | `ad_transcript` | `GET /v1/facebook/adLibrary/ad/transcript` | 1 cr; AI:short_free_long_paid | `transcript` | none | yes | unit |
| `facebook.answers` | `facebook` | `answers` | `GET /v1/facebook/answers` | 1 cr | `post` | none | no | unit |
| `facebook.comment_replies` | `facebook` | `comment_replies` | `GET /v1/facebook/post/comment/replies` | 1 cr | `comments` | cursor | no | unit |
| `facebook.comments` | `facebook` | `comments` | `GET /v1/facebook/post/comments` | 1 cr | `comments` | cursor | no | unit |
| `facebook.event_details` | `facebook` | `event_details` | `GET /v1/facebook/event/details` | 1 cr | `post` | none | no | unit |
| `facebook.events` | `facebook` | `events` | `GET /v1/facebook/events` | 1 cr | `feed` | cursor | no | yes |
| `facebook.group` | `facebook` | `group` | `GET /v1/facebook/group` | 1 cr | `profile` | none | no | unit |
| `facebook.group_posts` | `facebook` | `group_posts` | `GET /v1/facebook/group/posts` | 1 cr | `feed` | cursor | no | unit |
| `facebook.marketplace_item` | `facebook` | `marketplace_item` | `GET /v1/facebook/marketplace/item` | 1 cr | `post` | none | no | yes |
| `facebook.photos` | `facebook` | `photos` | `GET /v1/facebook/profile/photos` | 1 cr | `feed` | cursor | no | unit |
| `facebook.post` | `facebook` | `post` | `GET /v1/facebook/post` | 1 cr; AI:short_free_long_paid | `post` | none | yes | yes |
| `facebook.posts` | `facebook` | `posts` | `GET /v1/facebook/profile/posts` | 1 cr | `feed` | cursor | no | unit |
| `facebook.profile` | `facebook` | `profile` | `GET /v1/facebook/profile` | 1 cr | `profile` | none | yes | yes |
| `facebook.profile_events` | `facebook` | `profile_events` | `GET /v1/facebook/profile/events` | 1 cr | `feed` | cursor | no | unit |
| `facebook.reels` | `facebook` | `reels` | `GET /v1/facebook/profile/reels` | 1 cr | `feed` | cursor | no | unit |
| `facebook.transcript` | `facebook` | `transcript` | `GET /v1/facebook/post/transcript` | 1 cr; AI:short_free_long_paid | `transcript` | none | yes | unit |
| `facebook.videos` | `facebook` | `videos` | `GET /v1/facebook/profile/videos` | 1 cr | `feed` | cursor | no | unit |
| `flickr.post` | `flickr` | `post` | `GET /v1/flickr/post` | 1 cr | `post` | none | no | unit |
| `flickr.posts` | `flickr` | `posts` | `GET /v1/flickr/user/posts` | 1 cr | `feed` | cursor | no | unit |
| `flickr.profile` | `flickr` | `profile` | `GET /v1/flickr/profile` | 1 cr | `profile` | none | no | unit |
| `github.activity` | `github` | `activity` | `GET /v1/github/user/activity` | 1 cr | `feed` | cursor | no | unit |
| `github.contributions` | `github` | `contributions` | `GET /v1/github/user/contributions` | 1 cr | `profile` | none | no | unit |
| `github.followers` | `github` | `followers` | `GET /v1/github/user/followers` | 1 cr | `feed` | cursor | no | unit |
| `github.following` | `github` | `following` | `GET /v1/github/user/following` | 1 cr | `feed` | cursor | no | unit |
| `github.profile` | `github` | `profile` | `GET /v1/github/user` | 1 cr | `profile` | none | no | unit |
| `github.pull_requests` | `github` | `pull_requests` | `GET /v1/github/user/pull-requests` | 1 cr | `feed` | cursor | no | unit |
| `github.repositories` | `github` | `repositories` | `GET /v1/github/user/repositories` | 1 cr | `feed` | cursor | no | unit |
| `github.repository` | `github` | `repository` | `GET /v1/github/repository` | 1 cr | `post` | none | no | unit |
| `github.trending_developers` | `github` | `trending_developers` | `GET /v1/github/trending/developers` | 1 cr | `realtime` | none | no | unit |
| `github.trending_repositories` | `github` | `trending_repositories` | `GET /v1/github/trending/repositories` | 1 cr | `realtime` | none | no | unit |
| `google.ad` | `google` | `ad` | `GET /v1/google/ad` | 1 cr | `post` | none | yes | yes |
| `instagram.audio_reels` | `instagram` | `audio_reels` | `GET /v1/instagram/audio/reels` | 1 cr | `feed` | cursor | no | unit |
| `instagram.basic_profile` | `instagram` | `basic_profile` | `GET /v1/instagram/basic-profile` | 1 cr | `profile` | none | yes | unit |
| `instagram.comment_replies` | `instagram` | `comment_replies` | `GET /v1/instagram/post/comment/replies` | 1 cr | `comments` | cursor | no | unit |
| `instagram.comments` | `instagram` | `comments` | `GET /v2/instagram/post/comments` | 1 cr; `include_replies`=15 cr | `comments` | cursor | no | yes |
| `instagram.embed` | `instagram` | `embed` | `GET /v1/instagram/user/embed` | 1 cr | `profile` | none | no | unit |
| `instagram.highlight_detail` | `instagram` | `highlight_detail` | `GET /v1/instagram/user/highlight/detail` | 1 cr | `post` | none | no | unit |
| `instagram.highlights` | `instagram` | `highlights` | `GET /v1/instagram/user/highlights` | 1 cr | `feed` | none | no | unit |
| `instagram.post` | `instagram` | `post` | `GET /v1/instagram/post` | 1 cr; `download_media`=10 cr | `post` | none | yes | yes |
| `instagram.post_count` | `instagram` | `post_count` | `GET /v1/instagram/profile/post-count` | 1 cr | `profile` | none | no | unit |
| `instagram.posts` | `instagram` | `posts` | `GET /v2/instagram/user/posts` | 1 cr | `feed` | next_max_id | no | unit |
| `instagram.profile` | `instagram` | `profile` | `GET /v1/instagram/profile` | 1 cr | `profile` | none | yes | yes |
| `instagram.reels` | `instagram` | `reels` | `GET /v1/instagram/user/reels` | 1 cr | `feed` | max_id | no | unit |
| `instagram.tagged_posts` | `instagram` | `tagged_posts` | `GET /v1/instagram/user/tagged-posts` | 1 cr | `feed` | cursor | no | unit |
| `instagram.transcript` | `instagram` | `transcript` | `GET /v2/instagram/media/transcript` | 1 cr; AI:ai_only_long_paid | `transcript` | none | yes | yes |
| `instagram.trending` | `instagram` | `trending` | `GET /v1/instagram/reels/trending` | 1 cr | `realtime` | none | no | unit |
| `kick.clip` | `kick` | `clip` | `GET /v1/kick/clip` | 1 cr | `post` | none | no | unit |
| `kick.follower_count` | `kick` | `follower_count` | `GET /v1/kick/channel/follower-count` | 1 cr | `profile` | none | no | unit |
| `kick.live` | `kick` | `live` | `GET /v1/kick/livestream` | 1 cr | `realtime` | none | no | unit |
| `kick.transcript` | `kick` | `transcript` | `GET /v1/kick/clip/transcript` | 1 cr; AI:fallback_ai_long_paid | `transcript` | none | no | unit |
| `kick.video` | `kick` | `video` | `GET /v1/kick/video` | 1 cr | `post` | none | no | unit |
| `komi.link_in_bio` | `komi` | `link_in_bio` | `GET /v1/komi` | 1 cr | `link_in_bio` | none | yes | unit |
| `kwai.post` | `kwai` | `post` | `GET /v1/kwai/post` | 1 cr | `post` | none | no | unit |
| `kwai.posts` | `kwai` | `posts` | `GET /v1/kwai/user/posts` | 1 cr | `feed` | cursor | no | unit |
| `kwai.profile` | `kwai` | `profile` | `GET /v1/kwai/profile` | 1 cr | `profile` | none | no | unit |
| `linkbio.link_in_bio` | `linkbio` | `link_in_bio` | `GET /v1/linkbio` | 1 cr | `link_in_bio` | none | yes | unit |
| `linkedin.ad` | `linkedin` | `ad` | `GET /v1/linkedin/ad` | 1 cr | `post` | none | no | unit |
| `linkedin.company` | `linkedin` | `company` | `GET /v1/linkedin/company` | 1 cr | `profile` | none | no | yes |
| `linkedin.company_posts` | `linkedin` | `company_posts` | `GET /v1/linkedin/company/posts` | 1 cr | `feed` | page / page (1..7) | no | unit |
| `linkedin.job` | `linkedin` | `job` | `GET /v1/linkedin/job` | 1 cr | `post` | none | no | unit |
| `linkedin.post` | `linkedin` | `post` | `GET /v1/linkedin/post` | 1 cr | `post` | none | no | unit |
| `linkedin.profile` | `linkedin` | `profile` | `GET /v1/linkedin/profile` | 1 cr | `profile` | none | no | yes |
| `linkedin.transcript` | `linkedin` | `transcript` | `GET /v1/linkedin/post/transcript` | 1 cr; AI:native_only | `transcript` | none | no | unit |
| `linkme.link_in_bio` | `linkme` | `link_in_bio` | `GET /v1/linkme` | 1 cr | `link_in_bio` | none | yes | unit |
| `linktree.link_in_bio` | `linktree` | `link_in_bio` | `GET /v1/linktree` | 1 cr | `link_in_bio` | none | yes | yes |
| `pillar.link_in_bio` | `pillar` | `link_in_bio` | `GET /v1/pillar` | 1 cr | `link_in_bio` | none | yes | unit |
| `pinterest.board` | `pinterest` | `board` | `GET /v1/pinterest/board` | 1 cr | `feed` | cursor | no | unit |
| `pinterest.boards` | `pinterest` | `boards` | `GET /v1/pinterest/user/boards` | 1 cr | `feed` | none | no | unit |
| `pinterest.pin` | `pinterest` | `pin` | `GET /v1/pinterest/pin` | 1 cr | `post` | none | yes | yes |
| `pinterest.pins` | `pinterest` | `pins` | `GET /v1/pinterest/user/pins` | 1 cr | `feed` | cursor | no | unit |
| `pinterest.profile` | `pinterest` | `profile` | `GET /v1/pinterest/profile` | 1 cr | `profile` | none | no | unit |
| `pinterest.topic` | `pinterest` | `topic` | `GET /v1/pinterest/topic` | 1 cr | `feed` | none | no | unit |
| `reddit.comments` | `reddit` | `comments` | `GET /v1/reddit/post/comments` | 1 cr | `comments` | cursor (POST >8 KiB) | no | yes |
| `reddit.post` | `reddit` | `post` | `GET /v1/reddit/post` | 1 cr | `post` | none | no | unit |
| `reddit.profile` | `reddit` | `profile` | `GET /v1/reddit/profile` | 1 cr | `profile` | none | no | unit |
| `reddit.subreddit` | `reddit` | `subreddit` | `GET /v1/reddit/subreddit` | 1 cr | `feed` | after | yes | yes |
| `reddit.subreddit_details` | `reddit` | `subreddit_details` | `GET /v1/reddit/subreddit/details` | 1 cr | `profile` | none | yes | unit |
| `reddit.transcript` | `reddit` | `transcript` | `GET /v1/reddit/post/transcript` | 1 cr; AI:native_only | `transcript` | none | yes | unit |
| `rumble.comments` | `rumble` | `comments` | `GET /v1/rumble/video/comments` | 1 cr | `comments` | none | no | unit |
| `rumble.transcript` | `rumble` | `transcript` | `GET /v1/rumble/video/transcript` | 1 cr; AI:native_only | `transcript` | none | no | unit |
| `rumble.video` | `rumble` | `video` | `GET /v1/rumble/video` | 1 cr | `post` | none | no | unit |
| `rumble.videos` | `rumble` | `videos` | `GET /v1/rumble/channel/videos` | 1 cr | `feed` | cursor | no | unit |
| `snapchat.comments` | `snapchat` | `comments` | `GET /v1/snapchat/spotlight/comments` | 1 cr | `comments` | cursor | no | unit |
| `snapchat.profile` | `snapchat` | `profile` | `GET /v1/snapchat/profile` | 1 cr | `profile` | none | no | yes |
| `snapchat.spotlight` | `snapchat` | `spotlight` | `GET /v1/snapchat/spotlight` | 1 cr | `post` | none | no | unit |
| `soundcloud.artist` | `soundcloud` | `artist` | `GET /v1/soundcloud/artist` | 1 cr | `profile` | none | no | unit |
| `soundcloud.artist_tracks` | `soundcloud` | `artist_tracks` | `GET /v1/soundcloud/artist/tracks` | 1 cr | `feed` | cursor | no | unit |
| `soundcloud.track` | `soundcloud` | `track` | `GET /v1/soundcloud/track` | 1 cr | `post` | none | no | unit |
| `spotify.album` | `spotify` | `album` | `GET /v1/spotify/album` | 1 cr | `post` | none | no | unit |
| `spotify.artist` | `spotify` | `artist` | `GET /v1/spotify/artist` | 1 cr | `profile` | none | no | unit |
| `spotify.playlist` | `spotify` | `playlist` | `GET /v1/spotify/playlist` | 1 cr | `feed` | cursor | no | unit |
| `spotify.podcast` | `spotify` | `podcast` | `GET /v1/spotify/podcast` | 1 cr | `profile` | none | no | unit |
| `spotify.podcast_episodes` | `spotify` | `podcast_episodes` | `GET /v1/spotify/podcast/episodes` | 1 cr | `feed` | cursor | no | unit |
| `spotify.profile` | `spotify` | `profile` | `GET /v1/spotify/profile` | 1 cr | `profile` | none | no | unit |
| `spotify.track` | `spotify` | `track` | `GET /v1/spotify/track` | 1 cr | `post` | none | no | yes |
| `telegram.channel` | `telegram` | `channel` | `GET /v1/telegram/channel` | 1 cr | `profile` | none | yes | yes |
| `telegram.post` | `telegram` | `post` | `GET /v1/telegram/post` | 1 cr | `post` | none | yes | unit |
| `telegram.posts` | `telegram` | `posts` | `GET /v1/telegram/channel/posts` | 1 cr | `feed` | cursor | yes | unit |
| `threads.post` | `threads` | `post` | `GET /v1/threads/post` | 1 cr | `post` | none | yes | unit |
| `threads.posts` | `threads` | `posts` | `GET /v1/threads/user/posts` | 1 cr | `feed` | none | no | unit |
| `threads.profile` | `threads` | `profile` | `GET /v1/threads/profile` | 1 cr | `profile` | none | yes | yes |
| `tiktok.ad` | `tiktok` | `ad` | `GET /v1/tiktok/ad-library/ad` | 1 cr | `post` | none | no | unit |
| `tiktok.audience` | `tiktok` | `audience` | `GET /v1/tiktok/user/audience` | 26 cr | `profile` | none | no | yes |
| `tiktok.collection_videos` | `tiktok` | `collection_videos` | `GET /v1/tiktok/collection/videos` | 1 cr | `feed` | cursor | no | unit |
| `tiktok.comment_replies` | `tiktok` | `comment_replies` | `GET /v1/tiktok/video/comment/replies` | 1 cr | `comments` | cursor | no | unit |
| `tiktok.comments` | `tiktok` | `comments` | `GET /v1/tiktok/video/comments` | 1 cr | `comments` | cursor | no | unit |
| `tiktok.followers` | `tiktok` | `followers` | `GET /v1/tiktok/user/followers` | 1 cr | `feed` | min_time | no | unit |
| `tiktok.following` | `tiktok` | `following` | `GET /v1/tiktok/user/following` | 1 cr | `feed` | min_time | no | unit |
| `tiktok.live` | `tiktok` | `live` | `GET /v1/tiktok/live` | 1 cr | `realtime` | none | no | unit |
| `tiktok.product` | `tiktok` | `product` | `GET /v1/tiktok/product` | 1 cr | `post` | none | no | unit |
| `tiktok.product_reviews` | `tiktok` | `product_reviews` | `GET /v1/tiktok/shop/product/reviews` | 1 cr | `comments` | page / page | no | unit |
| `tiktok.profile` | `tiktok` | `profile` | `GET /v1/tiktok/profile` | 1 cr | `profile` | none | yes | yes |
| `tiktok.profile_region` | `tiktok` | `profile_region` | `GET /v1/tiktok/profile/region` | 1 cr | `profile` | none | no | unit |
| `tiktok.shop_products` | `tiktok` | `shop_products` | `GET /v1/tiktok/shop/products` | 1 cr | `feed` | cursor | no | unit |
| `tiktok.showcase` | `tiktok` | `showcase` | `GET /v1/tiktok/user/showcase` | 1 cr | `feed` | cursor | no | unit |
| `tiktok.song` | `tiktok` | `song` | `GET /v1/tiktok/song` | 1 cr | `post` | none | no | unit |
| `tiktok.song_videos` | `tiktok` | `song_videos` | `GET /v1/tiktok/song/videos` | 1 cr | `feed` | cursor | no | unit |
| `tiktok.transcript` | `tiktok` | `transcript` | `GET /v1/tiktok/video/transcript` | 1 cr; AI:fallback_ai_long_paid | `transcript` | none | no | unit |
| `tiktok.trending` | `tiktok` | `trending` | `GET /v1/tiktok/get-trending-feed` | 1 cr | `realtime` | none | no | unit |
| `tiktok.user_live` | `tiktok` | `user_live` | `GET /v1/tiktok/user/live` | 1 cr | `realtime` | none | no | unit |
| `tiktok.video` | `tiktok` | `video` | `GET /v2/tiktok/video` | 1 cr; `download_media`=10 cr | `post` | none | yes | yes |
| `tiktok.videos` | `tiktok` | `videos` | `GET /v3/tiktok/profile/videos` | 1 cr | `feed` | max_cursor | no | unit |
| `truthsocial.post` | `truthsocial` | `post` | `GET /v1/truthsocial/post` | 1 cr; `download_media`=10 cr | `post` | none | no | yes |
| `truthsocial.posts` | `truthsocial` | `posts` | `GET /v1/truthsocial/user/posts` | 1 cr | `feed` | next_max_id | no | unit |
| `truthsocial.profile` | `truthsocial` | `profile` | `GET /v1/truthsocial/profile` | 1 cr | `profile` | none | no | unit |
| `twitch.clip` | `twitch` | `clip` | `GET /v1/twitch/clip` | 1 cr | `post` | none | yes | unit |
| `twitch.profile` | `twitch` | `profile` | `GET /v1/twitch/profile` | 1 cr | `profile` | none | yes | yes |
| `twitch.schedule` | `twitch` | `schedule` | `GET /v1/twitch/user/schedule` | 1 cr | `feed` | none | no | unit |
| `twitch.transcript` | `twitch` | `transcript` | `GET /v1/twitch/clip/transcript` | 1 cr; AI:fallback_ai_long_paid | `transcript` | none | no | unit |
| `twitch.videos` | `twitch` | `videos` | `GET /v1/twitch/user/videos` | 1 cr | `feed` | none | no | unit |
| `twitter.community` | `twitter` | `community` | `GET /v1/twitter/community` | 1 cr | `profile` | none | no | unit |
| `twitter.community_posts` | `twitter` | `community_posts` | `GET /v1/twitter/community/tweets` | 1 cr | `feed` | none | no | unit |
| `twitter.post` | `twitter` | `post` | `GET /v1/twitter/tweet` | 1 cr | `post` | none | yes | yes |
| `twitter.posts` | `twitter` | `posts` | `GET /v1/twitter/user-tweets` | 1 cr | `feed` | none | no | unit |
| `twitter.profile` | `twitter` | `profile` | `GET /v1/twitter/profile` | 1 cr | `profile` | none | yes | yes |
| `twitter.transcript` | `twitter` | `transcript` | `GET /v1/twitter/tweet/transcript` | 1 cr; AI:ai_only_long_paid | `transcript` | none | yes | unit |
| `youtube.channel` | `youtube` | `channel` | `GET /v1/youtube/channel` | 1 cr | `profile` | none | yes | yes |
| `youtube.comment_replies` | `youtube` | `comment_replies` | `GET /v1/youtube/video/comment/replies` | 1 cr | `comments` | continuationToken | no | unit |
| `youtube.comments` | `youtube` | `comments` | `GET /v1/youtube/video/comments` | 1 cr | `comments` | continuationToken | no | unit |
| `youtube.community_post` | `youtube` | `community_post` | `GET /v1/youtube/community-post` | 1 cr | `post` | none | no | unit |
| `youtube.community_posts` | `youtube` | `community_posts` | `GET /v1/youtube/channel/community-posts` | 1 cr | `feed` | continuationToken | no | unit |
| `youtube.lives` | `youtube` | `lives` | `GET /v1/youtube/channel/lives` | 1 cr | `feed` | continuationToken | no | unit |
| `youtube.playlist` | `youtube` | `playlist` | `GET /v1/youtube/playlist` | 1 cr | `feed` | continuationToken | no | unit |
| `youtube.playlists` | `youtube` | `playlists` | `GET /v1/youtube/channel/playlists` | 1 cr | `feed` | continuationToken | no | unit |
| `youtube.shorts` | `youtube` | `shorts` | `GET /v1/youtube/channel/shorts` | 1 cr | `feed` | continuationToken | no | unit |
| `youtube.sponsors` | `youtube` | `sponsors` | `GET /v1/youtube/video/sponsors` | 1 cr | `post` | none | no | unit |
| `youtube.transcript` | `youtube` | `transcript` | `GET /v1/youtube/video/transcript` | 1 cr; AI:native_only | `transcript` | none | yes | yes |
| `youtube.trending` | `youtube` | `trending` | `GET /v1/youtube/shorts/trending` | 1 cr | `realtime` | none | no | unit |
| `youtube.video` | `youtube` | `video` | `GET /v1/youtube/video` | 1 cr | `post` | none | yes | yes |
| `youtube.videos` | `youtube` | `videos` | `GET /v1/youtube/channel-videos` | 1 cr | `feed` | continuationToken | no | unit |

### Automatic GET-to-POST overflow fallbacks (3 operations)

| Route ID | Primitive | Operation | Trigger | Mock |
| --- | --- | --- | --- | --- |
| `facebook.search.ad_company_ads.post` | `search` | `POST /v1/facebook/adLibrary/company/ads` | Automatic JSON POST when GET cursor/query exceeds 8,192 bytes | yes |
| `facebook.search.ad_library.post` | `search` | `POST /v1/facebook/adLibrary/search/ads` | Automatic JSON POST when GET cursor/query exceeds 8,192 bytes | yes |
| `reddit.comments.post` | `fetch` | `POST /v1/reddit/post/comments` | Automatic JSON POST when GET cursor/query exceeds 8,192 bytes | yes |

### Internal account operations (4 operations — excluded from public routing)

| Route ID | Operation | Credits | Purpose | Mock |
| --- | --- | --- | --- | --- |
| `account.credit_balance` | `GET /v1/account/credit-balance` | 0 cr | Internal account telemetry for LimitSyncService; excluded from public routing. | yes |
| `account.api_usage` | `GET /v1/account/get-api-usage` | 0 cr | Internal account telemetry; excluded from public routing. | yes |
| `account.daily_usage_count` | `GET /v1/account/get-daily-usage-count` | 0 cr | Internal account telemetry; excluded from public routing. | yes |
| `account.most_used_routes` | `GET /v1/account/get-most-used-routes` | 0 cr | Internal account telemetry; excluded from public routing. | yes |

### Deferred enrichment operations (3 operations — excluded from public routing)

| Route ID | Operation | Base credits | `cache_max_age` | Status / Exclusion reason |
| --- | --- | --- | --- | --- |
| `creator_tools.detect_age_gender` | `GET /v1/detect-age-gender` | 1 cr | no | Deferred: AI demographic inference excluded from Search/Fetch primitives. |
| `creator_tools.find_creator_emails` | `GET /v1/find-creator-emails` | 10 cr | yes | Deferred to Phase 2 (Answers): multi-source enrichment returning contact emails. |
| `creator_tools.find_social_profiles` | `GET /v1/find-social-profiles` | 10 cr | yes | Deferred to Phase 2 (Answers): multi-source enrichment across platforms. |
