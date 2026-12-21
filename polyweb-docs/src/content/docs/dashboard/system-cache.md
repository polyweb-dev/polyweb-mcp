---
title: System cache
description: Configure system-wide vector storage, embedding, reranker, and volatility classifier models, test live connections, and manage cache capacity.
---

System admins configure shared caching infrastructure under **Settings → Administration**: the vector store, cache retrieval policy, and capacity live in **Storage** (`/system/storage`), and the embedding, reranker, and classifier models live in **Models** (`/system/models`). Both require `system.settings.write`; the former `/system/cache` path redirects to Storage. Projects inherit these defaults and can override caching policies—plus reranker and volatility classifier models—in [Project settings and caching](/dashboard/project/#caching).

For the full architecture behind exact, semantic, and URL caching, see [Caching and result replay](/concepts/caching/).

## Vector storage and retrieval

On **Storage**, the **Vector storage** tab chooses how semantic vectors are stored:

- **SQLite** (`sqlite`): Embedded vector storage in the companion cache database (`<db-stem>-cache.db`). Requires no extra containers.
- **Qdrant** (`qdrant`): External vector database (available in Docker Compose via `docker compose --profile qdrant up -d`). Configure the Qdrant URL, base collection name, and an optional API key stored in an encrypted vault slot.

When Qdrant is selected, the **Collection name** hint previews the **Effective collection** (`<base_collection>_<embedding_fingerprint>`); until the server reports one, it explains that the name is suffixed automatically with the active embedding fingerprint. Polyweb derives the fingerprint from the active embedding model and dimensions so switching models starts a fresh collection automatically without cross-model collisions.

Press **Test connection** to run an SSRF-safe live probe against the configured vector store.

Below the tabs, **Cache retrieval policy** sets the system-wide **Retrieval strategy** (Exact only, Keyword (BM25), Dense, or Hybrid). Chips show what it depends on: the vector store, and the embedding and reranker models (linked to **Models**). Dense and hybrid retrieval warn when no embedding model is configured. Save the policy with **Save cache policy**; a Storage **Refresh** or a saved vector store reloads it, while SQL and trace saves leave an unsaved policy edit alone.

> **Local and Docker-internal endpoints**: Endpoints on `localhost`, private LANs, or Docker network hostnames (such as `http://qdrant:6333` or `http://embeddings:7997`) are blocked by default unless `POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true` (or the legacy alias `POLYWEB_CACHE_ALLOW_PRIVATE_ENDPOINTS=true`) is set in `.env`. See [Configuration](/setup/configuration/#caching-and-result-replay).

## Embedding model

Configured on **Models**. Powers dense retrieval for L2 semantic search caching. Supported backends:

- **None** (exact and BM25 only)
- **OpenAI-compatible** (`/v1/embeddings`, including MRL dimension truncation)
- **TEI** (Hugging Face Text Embeddings Inference)
- **FastEmbed** (in-process CPU embeddings)

Built-in presets cover common setups (plus **Custom** for any compatible endpoint):

- OpenRouter — BGE-M3 (`512d` MRL or `1024d`)
- OpenAI — `text-embedding-3-small`
- Local TEI — Jina v2 Small
- Local OpenAI-compatible
- Local FastEmbed (CPU)

API keys are optional so keyless self-hosted endpoints work without a secret. Press **Test connection** to verify reachability and detect actual vector dimensions; Polyweb flags dimension mismatches (including when an endpoint ignores MRL dimension requests). Changing the embedding provider, model, or dimensions displays a namespace-isolation notice because existing vectors belong to the previous fingerprint.

## Reranker model

Optional cross-encoder verification for grey-zone semantic candidates (scores between `cache_similarity_threshold` and `cache_fast_accept_threshold`). Supported backends:

- **Disabled**
- **OpenAI-compatible** (`/v1/rerank`)
- **TEI** (`/rerank`)
- **Cohere v2** (`/v2/rerank`)

Built-in presets include OpenRouter (MongoDB Rerank 3 Lite), Local TEI (MS MARCO MiniLM), Local OpenAI-compatible, Cohere (Rerank v3.5), and **Custom**. API keys are optional for local services, and **Test connection** runs a live probe before saving.

Individual projects can override the reranker model and secret in **General → Caching**.

## Query volatility classifier

Decides whether a query is `realtime`, `dynamic`, `semi_static`, or `evergreen` and sets its freshness cap:

- **Heuristic**: Built-in zero-latency classifier (default).
- **SystemOne HTTP**: External volatility classifier endpoint with built-in presets for OpenRouter (TypeSafe Jev 1.14 / Latest), Local SystemOne HTTP, and **Custom**. API key is optional.

Use the **Test query volatility** tester on **Models** to send a sample search or fetch query to the active classifier and inspect the returned category, recommended TTL, confidence, and reason before saving.

Individual projects can override the volatility classifier in **General → Caching**.

## Capacity, timeouts, and maintenance

On **Storage**, expand **Capacity, timeouts & maintenance** below the retrieval policy to adjust global safety bounds:

| Setting | Default | Meaning |
| --- | --- | --- |
| `lookup_timeout_ms` | `500` | Maximum time to wait for a cache lookup before falling back to a live provider call. |
| `max_cache_bytes` | `536870912` (512 MiB) | Maximum total size of the companion cache store before LRU eviction. |
| `max_entries` | `50000` | Maximum cached entries retained before eviction. |
| `cleanup_interval_seconds` | `300` | Background interval for sweeping expired entries. |

Press **Sweep expired entries** at any time to trigger an immediate cleanup (`POST /api/v1/system/cache/cleanup`).

## Managing cache from CLI and Admin MCP

Every system cache setting, secret slot, live probe, and classifier check is also available through:

- [`polyweb-admin cache`](/cli/admin/#cache--system-and-project-cache-configuration)
- [Admin MCP `cache` toolset](/mcp/admin/) (`get_system_cache_config`, `update_system_cache_config`, `set_system_cache_secret`, `test_system_cache_connection`, `classify_system_cache_query`, and project model equivalents)
