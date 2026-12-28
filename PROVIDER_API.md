# Provider Search and Fetch API options

This document is the source of truth for provider-native Search and Fetch
options exposed by the Polyweb MCP REST API and MCP tools. It covers the ten
providers registered by Polyweb MCP (with ScrapeCreators pinned to the
**2026-12-20** OpenAPI snapshot, enabled by default with `enable_mask=7` and keyed-only).
The vendor links below are their current official API references; update this
document and the typed request models together when those references change.

## Polyweb MCP request shape

`SearchRequest` keeps common fields (`query`, `limit`, `mode`, `language`,
`country_code`, and `domains`) and routing together. The optional
`providerOptions` object follows `routing` and precedes `fanout`:

```json
{
  "query": "latest climate research",
  "limit": 10,
  "routing": {
    "mode": "prefer",
    "providers": ["exa"],
    "allow_fallback": true
  },
  "providerOptions": {
    "exa": {
      "type": "deep-lite",
      "contents": {"highlights": true}
    }
  },
  "fanout": false
}
```

`FetchRequest` has the same optional `providerOptions` field immediately after
`routing`. Its provider entries are Fetch-specific. The old top-level `tavily`
object is removed; Tavily options now live at
`providerOptions.tavily`. Provider keys and their nested fields are optional,
strictly typed, and reject unknown fields. Options are passed only to the
provider selected by routing. They never select a provider or change routing.

Common request values continue to supply defaults where a provider has an
equivalent parameter: `limit` maps to its result/page count, `language` and
`country_code` map to the provider's locale fields, and `domains` supplies an
include-domain filter. An explicit provider option takes precedence over its
equivalent common default. For example, `providerOptions.you.include_domains`
replaces `domains` for You.com; it is not merged with the common list. Fields
without an upstream equivalent remain Polyweb MCP-only and are not forwarded.
`providerOptions` does not change `routing.providers`, routing mode, or
fallback behavior.

REST `POST /search` and `POST /fetch`, and the MCP Search and Fetch tools,
always require a credential; there is no anonymous execution. REST accepts a
human access JWT (with a `project_id` where the account is an active member) or
a project API key (`Authorization: Bearer fs_live_...`); MCP over HTTP and stdio
accepts project API keys only. A key executes only in its own project with its
own `search.execute`/`fetch.execute` scopes; a supplied `project_id` must name
that project. Unknown, expired and revoked keys receive a generic 401, a missing
scope 403, a foreign project 404 and an archived project 409, all before any
provider access. Keys are issued with a default 90-day lifetime when
`expires_at` is omitted, never expire when `expires_at` is `null`, and keep
their lifetime on rotation unless it is changed; see the README section
"Project API keys". Provider-level quota and rate admission still applies, with
server-configured provider credentials and shared budgets; there is no
per-caller spend cap. Account, trace, and provider-control routes accept human
sessions only.

The shared `mode` and vendor modes are distinct contracts. Where both express
the same provider setting, an explicit nested option wins; Tavily rejects a
conflict between `mode` and `search_depth`. Parallel's historic
`extra_bundles` field remains accepted for contract compatibility, but the
current `/v1/search` API has no such field. A non-zero value is rejected as a
normalized `bad_request` before vendor I/O rather than silently discarded.
For Parallel, use `providerOptions.parallel.search_queries`,
`objective`, `mode`, and `advanced_settings.max_results` to control its
documented search request. `extra_bundles` does not affect routing or options.

Provider-native features which do not fit the normalized `SearchResult` or
`FetchedDocument` shape are retained in `provider_metadata` when returned by
the provider. Search result details that belong to an individual result stay
in that result's `metadata`. This preserves requested vendor details without
changing the common result shape. `provider_metadata` is optional and omitted
when no provider-specific response data is available.

## Supported providers

Option names below are Polyweb MCP's JSON field names (snake case inside the
exact outer key `providerOptions`). Adapters map them to the vendor's wire
names and value shapes. Common fields such as `query`, `limit`, `url`, and
`max_chars` are not repeated in each list.

### Brave (`brave`)

Official references: [Web Search](https://api-dashboard.search.brave.com/api-reference/web/search/get),
[LLM Context](https://api-dashboard.search.brave.com/api-reference/ai/llm_context/get).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `search_type` (`web` or `llm_context`), `api_version`, `country`, `search_lang`, `ui_lang`, `offset`, `freshness`, `safesearch`, `spellcheck`, `text_decorations`, `result_filter`, `units`, `goggles`, `extra_snippets`, `summary`, `enable_rich_callback`, `include_fetch_metadata`, `operators`, `no_cache`, `location` | `location` maps to Brave's `X-Loc-*` headers. `limit` maps to `count` (up to 20 for Web Search and 50 for LLM Context). `result_filter` accepts `discussions`, `faq`, `infobox`, `news`, `query`, `summarizer`, `videos`, `web`, and `locations`. `goggles` accepts one to three rules/URLs. `offset` is Web Search only. Context controls below apply only to `llm_context`. |
| Search (`llm_context` only) | `maximum_number_of_urls`, `maximum_number_of_tokens`, `maximum_number_of_snippets`, `maximum_number_of_tokens_per_url`, `maximum_number_of_snippets_per_url`, `context_threshold_mode`, `enable_local`, `enable_source_metadata` | LLM Context is Brave's query-driven retrieval/context endpoint, not an arbitrary URL fetch API or a separate Answers endpoint. `ui_lang`, `summary`, `text_decorations`, `result_filter`, and `offset` are Web Search-only. |
| Fetch | Not supported | Brave does not expose a general URL Fetch endpoint. Use another routed provider for Fetch. |

### Exa (`exa`)

Official references: [Search](https://exa.ai/docs/reference/search),
[Contents](https://exa.ai/docs/reference/get-contents).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `type` (`instant`, `fast`, `auto`, `deep-lite`, `deep`, `deep-reasoning`), `category`, `include_domains`, `exclude_domains`, `start_published_date`, `end_published_date`, `moderation`, `additional_queries`, `user_location`, `compliance`, `output_schema`, `objective`, `system_prompt`, `user_identifier`, `contents` | `limit` maps to Exa `numResults`. `contents` accepts `text` (boolean or `max_characters`), `highlights` (boolean or `query`, `highlights_per_url`, `num_sentences`, `highlights_text_length`), `summary` (boolean or `query`, `max_characters`), `extras` (`links`, `image_links`, `rich_image_links`, `rich_links`, `code_blocks`), `livecrawl_timeout`, `max_age_hours`, `snapshot_as_of`, `subpages`, `subpage_target`, `compliance`, and `user_identifier`. Search output schema is JSON-valued. |
| Fetch | `text`, `highlights`, `summary`, `extras`, `livecrawl_timeout`, `max_age_hours`, `snapshot_as_of`, `subpages`, `subpage_target`, `compliance`, `user_identifier` | Uses Exa Contents for the requested URL. The nested extraction options have the same shapes listed under Search `contents`. |

`compliance="hipaa"` and user identifiers have vendor-specific eligibility and
privacy constraints; see Exa's references. Streaming/SSE delivery is not
exposed through the normalized Polyweb MCP API.

### Firecrawl (`firecrawl`)

Official references: [Search](https://docs.firecrawl.dev/api-reference/endpoint/search),
[Scrape](https://docs.firecrawl.dev/api-reference/endpoint/scrape).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `sources` (`web`, `images`, `news`, `alexandria`), `domain_tools`, `tool_detail`, `categories` (`developer`, `gov`, `research`, `pdf`, as strings or `{type: ...}` objects), `include_domains`, `exclude_domains`, `tbs`, `location`, `country`, `safe`, `timeout`, `ignore_invalid_urls`, `highlights`, `enterprise` (one-element list: `anon` or `zdr`), `scrape_options`, `threat_protection` | `limit` maps to Firecrawl `limit`. Search can request scraped result content through `scrape_options`; its nested fields are listed under Fetch. `include_domains` and `exclude_domains` are mutually exclusive. `gov` cannot be combined with another category. Alexandria tool contracts and result sections without a normalized URL are preserved in `provider_metadata.data`. |
| Fetch | `formats`, `only_main_content`, `only_clean_content`, `include_tags`, `exclude_tags`, `max_age`, `min_age`, `headers`, `wait_for`, `mobile`, `skip_tls_verification`, `timeout`, `parsers`, `actions`, `location`, `remove_base64_images`, `block_ads`, `proxy`, `store_in_cache`, `lockdown`, `check_prompt_injection`, `redact_pii`, `profile`, `zero_data_retention`, `domain_tools`, `tool_detail`, `threat_protection` | Uses Firecrawl Scrape for the requested URL. `formats` accepts strings or typed format objects. Format objects support `type`, `prompt`, `schema`, `selector`, `attributes`, `full_page`, `quality`, `viewport`, `mode`, `question`, and `query`. Parsers configure `pdf`/`image`; actions configure documented browser actions; `redact_pii`, `profile`, and `threat_protection` use typed nested objects. |

Firecrawl's `question` scrape format is part of Scrape, not the separate
Firecrawl `/answer` endpoint. Crawl, batch scrape, monitors, agents, and other
non-Search/non-Scrape operations are outside the Polyweb MCP request surface.

### Keenable (`keenable`)

Official references: [Search](https://docs.keenable.ai/api-reference/search),
[Fetch](https://docs.keenable.ai/api-reference/fetch).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `mode` (`pro` or `realtime`), `site`, `acquired_after`, `acquired_before`, `published_after`, `published_before`, `query_time`, `snippet_max_length` | `limit` maps to Keenable `max_results`. |
| Fetch | `live`, `prompt` | `max_chars` maps to the Fetch endpoint's `max_chars`. `live` requests a fresh page instead of an indexed copy; `prompt` guides extraction. |

### Parallel (`parallel`)

Official references: [Search](https://docs.parallel.ai/api-reference/search/search),
[Extract](https://docs.parallel.ai/api-reference/extract/extract),
[Search advanced settings](https://docs.parallel.ai/guides/search),
[Extract advanced settings](https://docs.parallel.ai/guides/extract).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `search_queries`, `objective`, `mode` (`turbo`, `fast`, `basic`, `advanced`), `max_chars_total`, `session_id`, `client_model`, `advanced_settings` | `advanced_settings` contains `source_policy` (`include_domains`, `exclude_domains`, `after_date`), `fetch_policy` (`max_age_seconds`, `timeout_seconds`, `disable_cache_fallback`), `excerpt_settings.max_chars_per_result`, `location`, and `max_results`. `search_queries` are keyword queries; `objective` expresses the goal. |
| Fetch | `objective`, `search_queries`, `max_chars_total`, `session_id`, `client_model`, `advanced_settings` | Uses Parallel Extract. `advanced_settings` contains `fetch_policy`, `excerpt_settings.max_chars_per_result`, and `full_content` (boolean or `max_chars_per_result`). The shared single-URL Fetch contract is translated to the endpoint's URL list. |

Parallel's `/v1/search` does not document `extra_bundles`; non-zero
`extra_bundles` is rejected before the request. Parallel Task, Responses,
Image Search, and other endpoints are not part of this Search/Extract surface.

Parallel also supports per-credential OAuth (`auth_mode: "oauth"`), connected
through the device flow routes described in the README section "Provider
credentials, bindings, pools and allocations". Its grant is scoped to account
balance reads (`balance:read`), so an OAuth credential serves no Search or
Fetch operation and a binding of it cannot enable one.

### ScrapeCreators (`scrapecreators`)

Official references: [ScrapeCreators Docs](https://docs.scrapecreators.com/),
[Pinned OpenAPI (`2026-12-20`, SHA-256 `15a3d0c99b0573b8dcf04fa7c2b149f7fdf1a6fb5491902643192d3302469e53`)](https://docs.scrapecreators.com/openapi.json).

**Default enablement & kill switch.** ScrapeCreators is registered with `enable_mask=7`
(`ALL_BITS`, matching all other providers). Because it has no keyless tier, existing
installations see zero behavioral change until an administrator adds a vault key and assigns
a project pool; disabling globally (`enable_mask=6`) stops all calls immediately. See
[polyweb-docs/src/content/docs/providers/scrapecreators.md](polyweb-docs/src/content/docs/providers/scrapecreators.md)
for the complete 214-operation inventory, staged rollout playbook, and rollback
procedure.

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search (40 primary routes across 15 platforms + 2 automatic `POST` overflow fallbacks) | `platform` (default `google`; also `apple_music`, `cosmos`, `facebook`, `flickr`, `instagram`, `linkedin`, `pinterest`, `reddit`, `rumble`, `spotify`, `threads`, `tiktok`, `twitter`, `youtube`), `resource`, `cursor`, `page`, `country`, `region`, `countries`, `language`, `location`, `subreddit`, `handle`, `domain`, `advertiser_id`, `advertiser_name`, `adv_biz_ids`, `company`, `company_id`, `company_name`, `page_id`, `category_id`, `topic`, `date_posted`, `upload_date`, `timeframe`, `date_listed`, `start_date`, `end_date`, `start_time`, `end_time`, `sort_by`, `filter`, `duration`, `search_type`, `result_type`, `ad_type`, `ad_status`, `ad_platform`, `ad_reach`, `media_type`, `format`, `status`, `condition`, `availability`, `delivery_method`, `gender`, `ages`, `lat`, `lng`, `radius_km`, `min_price`, `max_price`, `trim`, `get_ad_details`, `keyword_only`, `include_extras` | Default route is `GET /v1/google/search` (pages `1..11`; page `12` fails validation locally before I/O). Normalizes all vendor pagination tokens behind `cursor` input and `provider_metadata.next_cursor` output (omitted at terminal page). Automatically switches `GET` to JSON `POST` when the cursor/query exceeds 8,192 bytes on `/v1/facebook/adLibrary/search/ads` and `/v1/facebook/adLibrary/company/ads` only. Explicit non-Google platforms, resources, cursors, or filters lock routing to `scrapecreators` and never fall back across unrelated providers or mix cursors. |
| Fetch (164 primary routes across 30 platforms + 1 automatic `POST` overflow fallback) | `platform`, `resource`, `cursor`, `page`, `cache_max_age` (`1d`, `3d`, `7d`, `14d`, `30d`), `handle`, `user_id`, `channel_id`, `page_id`, `group_id`, `room_id`, `item_id`, `product_id`, `comment_id`, `feedback_id`, `subreddit`, `expansion_token`, `language`, `spoken_language_code`, `region`, `sort_by`, `filter_by`, `timeframe`, `time_window`, `direction`, `feed`, `repo_type`, `since`, `until`, `year`, `count`, `trim`, `download_media`, `get_transcript`, `original_audio`, `use_ai_as_fallback`, `allow_long_transcription`, `include_extras`, `include_replies`, `include_pinned`, `require_play_counts`, `include_play_count`, `allow_estimated`, `get_business_hours`, `include_gated_profile` | Strictly 1 upstream HTTP call per Fetch request (no hidden multi-call fanout or ID chaining). Routes supported URLs deterministically across 30 platforms and selects URL-anchored sub-views via `resource` (`profile`, `basic_profile`, `posts`, `videos`, `reels`, `comments`, `comment_replies`, `transcript`, `audience`, etc.). Automatically switches `GET` to JSON `POST` when cursor/query exceeds 8,192 bytes on `/v1/reddit/post/comments`. Returns LLM-readable Markdown in `document.content` and bounded approved fields in `document.metadata` (never raw billing/contact/diagnostic fields). |

**Exclusions & cost guardrails:**

* **4 internal account operations** (`GET /v1/account/credit-balance`, `/v1/account/get-api-usage`, `/v1/account/get-daily-usage-count`, `/v1/account/get-most-used-routes`) are excluded from public Search/Fetch routing; `/v1/account/credit-balance` is used internally for 0-credit authoritative balance sync.
* **3 deferred enrichment operations** (`GET /v1/find-social-profiles`, `/v1/find-creator-emails`, `/v1/detect-age-gender`) are rejected before I/O and deferred to future multi-hop Answers workflows.
* **`allow_long_transcription=true`** (paid AI transcription at `10 * ceil(duration_seconds / 60)` credits) is fail-closed: it requires `scrapecreators_paid_transcript_enabled=true` (and `multi_credit_enabled=true`, `max_credits_per_call >= 10`) **and** an enforceable upstream duration cap; caller-supplied duration is never trusted, so unbounded paid AI calls are rejected with `422 budget_price_unknown` before vendor I/O.
* **Project cost ceilings:** Default `scrapecreators_max_credits_per_call=1`, `scrapecreators_multi_credit_enabled=false`, `scrapecreators_paid_transcript_enabled=false`. Multi-credit routes (`download_media` 10 cr, Instagram `include_replies` 15 cr, Google company `get_ad_details` 25 cr, TikTok `audience` 26 cr) require both project-admin opt-in and explicit request flags (`auto` routing never auto-selects paid multipliers). URL query smuggling of multiplier flags is rejected (`403 policy_denied`).

**Caching, privacy & reliability:**

* **Dual-tier caching:** Always project-scoped (`project:<account_id>:<project_id>`). L2 semantic matching is disabled for paginated, geo-targeted, or non-Google/filtered ScrapeCreators searches. On the 34 enabled cacheable Fetch routes (of 36 `cache_max_age` routes in OpenAPI, 2 are deferred), Polyweb auto-selects the largest `cache_max_age` bucket (`1d`, `3d`, `7d`, `14d`, `30d`) `<= min(effective_ttl, caller_max_age)` **only** when `cache_mode="auto"`, `download_media=false`, and project admin enabled `scrapecreators_upstream_cache_enabled=true` (default `false`). Confirmed 0-credit upstream hits (`cached: true` + `credits_charged: 0`) refund 100% of reserved credits/micros, stamp `cache.tier="upstream"`, and anchor local expiry strictly to `cached_at`. `cache_mode="cached"` is strictly local and never invokes vendor I/O or quota probes.
* **Trace policy & secret stripping:** ScrapeCreators follows the project's `Trace policy → Payload detail` setting (`Full requests` or `Metadata only`) and per-request `zero_data_retention` rules identically to all other providers, including `get_result` replay and project-scoped cache entry listings. API keys (`x-api-key`, `sc_*`), auth headers, cookies, tokens, vault credentials, and raw vendor billing/credit-balance envelopes (`creditCount`, `credits_remaining`) remain strictly stripped at capture and normalization time.
* **Failure, retry & settlement:** Authority-wide concurrency defaults to `16` (`POLYWEB_SCRAPECREATORS_MAX_CONCURRENCY`, ceiling `499`) shared across requests, probes, balance syncs, and retries. Retries confirmed `500`/`503` at most once honoring `Retry-After` within deadline (`35s` provider / `45s` outer budget; `90s` / `100s` for approved transcript routes). Disambiguates per-key `402` (`api_key_credit_limit_exceeded`, disables only that key generation) from team-wide `402` (`insufficient_credits`). Proven pre-send/4xx/5xx failures release at 0 credits; uncertain post-send disconnects/timeouts persist as `pending` in `dispatch_settlements` until reconciled with trustworthy evidence.

### Serper.dev (`serper`)

Official references: [Serper Search API](https://serper.dev/playground),
[Serper Scrape API](https://scrape.serper.dev).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `search_type` (`search`, `news`, `images`, `videos`, `scholar`, `patents`, `shopping`, `places`, `maps`), `gl`, `hl`, `location`, `tbs`, `page`, `autocorrect`, `ll` | `limit` maps to `num`. Shared `country_code` and `language` supply defaults for `gl` and `hl` when omitted in `providerOptions.serper`. Dispatches `POST https://google.serper.dev/{search_type}` with `X-API-KEY`. Top-level SERP features (`knowledgeGraph`, `answerBox`, `peopleAlsoAsk`, `relatedSearches`, `searchParameters`) stay in `provider_metadata`. |
| Fetch | `include_markdown` (default `true`), `include_links`, `include_images`, `include_videos` | Dispatches URL-only `POST https://scrape.serper.dev` with `X-API-KEY`. Shared `max_chars` truncates normalized content after fetch. |

### Tavily (`tavily`)

Official references: [Search](https://docs.tavily.com/documentation/api-reference/endpoint/search),
[Extract](https://docs.tavily.com/documentation/api-reference/endpoint/extract).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `search_depth` (`basic`, `advanced`, `fast`, `ultra-fast`), `chunks_per_source`, `topic` (`general`, `news`, `finance`), `time_range`, `start_date`, `end_date`, `days`, `include_domains`, `exclude_domains`, `include_answer` (boolean or `basic`/`advanced`), `include_raw_content` (boolean or `markdown`/`text`), `include_images`, `include_image_descriptions`, `include_published_date`, `filter_by_published_date`, `include_domains_mode` (`restrict`/`prefer`), `language`, `filter_by_language`, `safe_search`, `auto_parameters`, `include_favicon`, `exact_match`, `country` | `limit` maps to `max_results`. Shared `mode` supplies the default depth; explicit `search_depth` takes precedence, and incompatible `basic`/`advanced` values are rejected. Usage reporting remains enabled by the adapter for metering. |
| Fetch | `extract_depth` (`basic` or `advanced`), `format` (`markdown` or `text`), `query`, `chunks_per_source`, `include_images`, `include_favicon`, `timeout` | Uses Tavily Extract for the requested URL. URL list and usage reporting are controlled by the adapter. |

Tavily `/answer`, map, crawl, research, and other endpoints are excluded from
this Search/Extract contract.

### TinyFish (`tinyfish`)

Official references: [Search API](https://docs.tinyfish.ai/search-api/reference),
[Fetch API](https://docs.tinyfish.ai/fetch-api/reference).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `purpose`, `location`, `language`, `include_domains`, `exclude_domains`, `recency_minutes`, `after_date`, `before_date`, `domain_type` (`web`, `news`, `research_paper`), `pub_year_min`, `pub_year_max`, `page` | TinyFish Search has no documented result-count parameter and returns its vendor-defined page size (currently 10); `limit` caps the normalized result list. `page` selects a zero-based page (0–10). `recency_minutes` cannot be combined with explicit date bounds. Publication-year filters apply to research-paper search. |
| Fetch | `purpose`, `format` (`markdown`, `html`, `json`), `links`, `image_links`, `iframe_links`, `ttl`, `per_url_timeout_ms`, `if_none_match`, `if_modified_since`, `include_etag_and_last_modified`, `include_selectors`, `exclude_selectors`, `highlights` | `highlights` accepts `query`, `max_snippets`, `max_characters`, and `include_full_page_text`. Shared `max_chars` truncates normalized content after fetch. Polyweb MCP Fetch currently sends one URL per call. |

### You.com (`you`)

Official references: [Search](https://you.com/docs/api-reference/search/v1-search),
[Contents](https://you.com/docs/api-reference/contents).

| Operation | Polyweb MCP provider options | Notes |
| --- | --- | --- |
| Search | `freshness`, `offset`, `country`, `language`, `safesearch` (`off`, `moderate`, `strict`), `knowledge` (`core`), `include_domains`, `exclude_domains`, `boost_domains`, `strict_operators`, `extraction`, `crawl_timeout`, `livecrawl`, `livecrawl_formats` | `limit` maps to `count`. `extraction` accepts `mode` (`highlights` or `full_page`), `source` (`blend`, `cache`, `fetch`), `highlights.total_max_tokens`, or `full_page.extraction_formats` (`html`, `markdown`). Domain include/exclude filters are mutually exclusive; `boost_domains` cannot be combined with `include_domains`. `livecrawl` options are deprecated by You.com but remain accepted by its current Search reference. |
| Fetch | `formats` (`markdown`, `html`, `metadata`), `crawl_timeout`, `max_age` | Uses You.com Contents for one URL. `formats` selects returned content and metadata representations. |

## Response contract

Provider-specific response details are available through the normalized
contract as follows:

* Search returns the shared `results` array. Per-result vendor fields such as
  images, score, highlights, or source data belong in `results[].metadata`.
* Fetch returns the shared `document`; vendor metadata belongs in
  `document.metadata`.
* Response-level identifiers, warnings, usage data, and unassociated vendor
  result sections are placed in optional `provider_metadata` when available.
* Existing common fields (`provider`, `usage`, `participating_providers`, and
  `waterfall`) retain their existing meanings. Provider options do not change
  the normalized response shape or routing trace.

MCP `search` and `fetch` use the same Pydantic request and response contracts
as REST. The REST OpenAPI schema and MCP JSON-schema therefore expose the same
`providerOptions` provider entries and validation rules.

## Model and adapter coverage

`src/polyweb/models/provider_options.py` defines the accepted nested
options. The operation-specific adapters are responsible for mapping those
fields to vendor wire names, preserving useful upstream response metadata,
and translating upstream errors into the Polyweb MCP error contract. Unknown
fields are rejected rather than passed through. Options that Polyweb MCP does
not expose are intentionally excluded until a typed mapping, normalization,
and test can be provided.
