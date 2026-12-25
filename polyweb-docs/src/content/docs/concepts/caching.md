---
title: Caching and result replay
description: How Polyweb caches searches and fetched pages across exact, semantic, and URL tiers, isolates scopes, classifies freshness, and replays recent results.
---

Polyweb includes a three-tier cache for `search` and `fetch` calls plus a time-limited, in-memory replay store for recent responses. Cached answers return in milliseconds without spending provider credits or consuming rate-limit capacity.

## Companion cache database

Cache records live in a companion SQLite database separate from your primary `polyweb.db` so cache writes never contend with authentication, vault, or budget locks. By default it sits next to `POLYWEB_DB` as `<db-stem>-cache.db` (override with `POLYWEB_CACHE_DB`, or disable globally with `POLYWEB_CACHE_ENABLED=false`).

## Cache tiers

### L1 — Exact search cache (`exact`)

Matches repeat searches after normalizing the query (NFKC normalization, lowercasing, whitespace collapsing, and stripping trailing `?`) combined with a canonical context hash of routing mode, search depth, language, country, domains, fanout, and normalized `providerOptions`. `limit` and cache-bypass flags are excluded from the key so a larger cached result set can serve smaller limits.

### L2 — Semantic, sparse, and hybrid search cache (`semantic`, `bm25`, `hybrid`)

Opt in per project via `cache_semantic_enabled` once a system embedding model is configured under [System cache](/dashboard/system-cache/). Retrieval modes are `exact_only`, `dense`, `bm25`, and `hybrid` (default).

Vector storage runs either in embedded SQLite (`sqlite`) or an external Qdrant server (`qdrant`, available via `docker compose --profile qdrant`). When using Qdrant, Polyweb computes an `embedding_fingerprint` (16-character SHA-256 hash of `model_id|dimensions|v1|cosine`) and automatically scopes the collection name to `<base_collection>_<fingerprint>`. Changing the embedding model or dimensions starts a clean vector collection automatically so incompatible vectors never mix.

Semantic lookups run through a four-stage gate:

1. **Candidate retrieval**: Reciprocal Rank Fusion (`rrf_k = 60`) merges dense and BM25 candidates and keeps the top 5.
2. **Lexical and entity guard**: Deterministic checks reject candidates that diverge on key entities, versions, or temporal cues.
3. **Three-zone similarity decision**: Scores above `cache_fast_accept_threshold` (default `0.96`) accept directly; scores below `cache_similarity_threshold` (default `0.86`) miss; scores in the middle band go to the reranker (and fail closed if no reranker is available).
4. **Optional cross-encoder reranker**: When `cache_rerank_verify` is enabled (default `true`), the reranker must score the candidate at or above `cache_rerank_threshold` (default `0.90`).

### L3 — Canonical URL fetch cache (`url`)

Caches `POST /fetch` responses by canonicalized URL and extraction profile hash (excluding `max_chars`), with a default TTL of 3600 seconds (`fetch_cache_ttl_seconds`).

## Volatility classification and freshness

Not every query stays valid for the same length of time. Polyweb classifies queries into four volatility tiers so live prices, scores, and breaking news always hit a provider:

| Tier | Default lifetime | Examples |
| --- | --- | --- |
| `realtime` | `0` (never cached) | Stock prices, sports scores, current weather, breaking events |
| `dynamic` | Up to `180` seconds (`cache_ttl_dynamic_seconds`) | Recent releases, evolving news, daily status |
| `semi_static` | `300` seconds (`cache_ttl_seconds`) | General web lookups, product comparisons |
| `evergreen` | Up to `604800` seconds / 7 days (`cache_ttl_evergreen_seconds`) | Reference docs, historical facts, definitions |

Classification uses the built-in `heuristic` backend by default, or an external `systemone_http` classifier configured in [System cache](/dashboard/system-cache/) (and optionally overridden per project).

## Scopes and isolation

Every cache entry belongs to an account and is never served to another account. Within an account, `cache_scope` controls cross-project visibility:

| Scope | Read order | Write destination |
| --- | --- | --- |
| `account` (default) | Account-wide within your account | Account scope |
| `project_private_write` | Project scope first, then account scope | Project scope only |
| `project` | Project scope only | Project scope only |

`cache_scope` is system-constrained: a project can tighten isolation (for example `account` to `project_private_write` or `project`), but cannot widen past the system default.

## Per-request `cache_mode` and automatic bypasses

REST (`/search`, `/fetch`), MCP (`search`, `fetch`), CLI (`polyweb --cache-mode`), and the Playground all accept `cache_mode`:

- **`auto`** (default): Read from cache when allowed and populate cache on live misses.
- **`live`**: Skip cache lookup and do not write the response to cache.
- **`cached`**: Serve from cache only. On a miss, Polyweb returns HTTP `504` with `code: "cache_only_miss"` (and never calls an upstream provider).

Polyweb also automatically bypasses caching for privacy-sensitive and stateful requests:

- **Hard bypass (no read or write)**: `zero_data_retention: true`, Firecrawl `enterprise: ["zdr"]`, Exa `compliance: "hipaa"`, queries or URLs flagged for sensitive tokens/PII, stateful fetches (`headers`, `actions`, `profile`), `store_in_cache: false`, and You.com `extraction.source: "fetch"`.
- **Read bypass (fresh fetch)**: `brave.no_cache`, `max_age: 0`, `keenable.live`, `parallel.disable_cache_fallback`, and `tinyfish.if_modified_since`.
- **Semantic guard**: Paginated or geo-targeted Serper and ScrapeCreators queries, as well as non-Google or filtered ScrapeCreators searches, bypass semantic matching to avoid serving the wrong page, platform, or region.
- **ScrapeCreators dual-tier caching & project scope**: ScrapeCreators cache entries are always project-scoped (`project:<account_id>:<project_id>`) and redact raw query/URL previews. On the 34 enabled cacheable Fetch routes, Polyweb maps `min(effective_ttl, caller_max_age)` to the largest safe `cache_max_age` bucket (`1d`, `3d`, `7d`, `14d`, `30d`) only when `cache_mode="auto"`, `download_media=false`, and a project admin enables `scrapecreators_upstream_cache_enabled`. Confirmed 0-credit upstream hits (`cached: true`, `credits_charged: 0`) stamp `tier="upstream"`, refund 100% of reserved credits/micros, and anchor local expiry to `cached_at`. `cache_mode="cached"` stays strictly local and never calls ScrapeCreators upstream. See the [ScrapeCreators guide](/providers/scrapecreators/#dual-tier-caching-and-upstream-freshness-buckets).

## Project-level overrides

Project admins can tune caching per project under **General → Caching** ([Project settings and caching](/dashboard/project/#caching)):

- **Cache policy & thresholds**: Enable/disable caching or semantic matching, tighten `cache_scope`, and tune TTLs and similarity/rerank thresholds.
- **Cache model overrides**: Override the **Reranker** or **Volatility classifier** model, endpoint, and project-scoped vault API key per project (or inherit the system default). Embeddings remain system-managed so vector collections stay consistent.

Both system and project cache configurations are also manageable from [`polyweb-admin cache`](/cli/admin/#cache--system-and-project-cache-configuration) and the [Admin MCP `cache` toolset](/mcp/admin/).

## Scoped result replay

Polyweb keeps an in-memory, project-scoped LRU + TTL replay buffer for recent `search` and `fetch` responses (defaults: 900 seconds TTL, 500 entries, 32 MiB total, 4 MiB per entry; configurable via `POLYWEB_RESULT_REPLAY_*` in [Configuration](/setup/configuration/#caching-and-result-replay)).

- **REST**: `GET /results/{request_id}?view=full|summary` (default `view=full`, returns `Cache-Control: no-store`).
- **MCP**: [`get_result`](/mcp/get-result-tool/) (`request_id`, default `view="summary"` so agents can inspect a compact overview before pulling full text).

Replay uses `usage.request_id` (or the `X-Request-Id` / `X-Trace-Id` response header), never calls an upstream provider, and never bills. Zero-data-retention calls, projects with `metadata_only` trace policy, and all ScrapeCreators requests (which enforce capture-time metadata-only privacy) are excluded from replay storage.

## Next steps

- [System cache](/dashboard/system-cache/): configure Qdrant, embedding/reranker/classifier presets, and capacity limits.
- [Project settings and caching](/dashboard/project/#caching): tune per-project cache policies and model overrides.
- [Usage](/dashboard/usage/#cache): inspect hit rates, savings, volatility breakdowns, and pin or purge cached entries.
- [`get_result` tool](/mcp/get-result-tool/): replay recent results from an AI agent.
