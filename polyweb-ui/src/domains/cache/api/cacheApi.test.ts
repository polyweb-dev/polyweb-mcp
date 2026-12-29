import { afterEach, describe, expect, it, vi } from "vitest"
import { formatEntryKindLabel } from "../model/entries"
import {
  categoryHint, formatBackendLabel, formatBytes, formatPercent, formatRetrievalModeLabel,
} from "../model/metrics"
import {
  cleanupProjectCache, decodeCacheCleanupResult, decodeCacheEntriesPage, decodeCacheMetrics,
  deleteProjectCacheEntry, getProjectCacheMetrics, listProjectCacheEntries, patchProjectCacheEntry,
  purgeProjectCache,
} from "./cacheApi"
import { installFetchStub, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"

const METRICS_PAYLOAD = {
  window_hours: 24,
  total_lookups: 20,
  total_hits: 15,
  total_misses: 5,
  total_bypasses: 1,
  hit_rate: 0.75,
  hits_by_tier: { exact: 10, hybrid: "5", invalid: "NaN" },
  estimated_savings_usd: "0.05",
  quota_calls_avoided: 15,
  avg_hit_latency_ms: 12,
  avg_miss_latency_ms: 210,
  speedup_factor: 17.5,
  storage_entries: 42,
  storage_bytes: 2048,
  max_cache_bytes: 536_870_912,
  head_hit_share: 0.68,
  one_hit_tail_ratio: 0.24,
  categories: [
    { category: "semi_static", entries: 12, pinned_entries: 2, payload_bytes: 1024, hits: 9, misses: 3, hit_rate: 0.75, avg_ttl_seconds: 3600 },
    { category: "unknown_category", entries: 1 },
  ],
  timeline: [
    { bucket_start: "2026-12-13T10:00:00Z", exact_hits: 7, semantic_hits: 2, bm25_hits: 1, hybrid_hits: 1, url_hits: 1, misses: 3, bypasses: 0, hit_rate: 0.8, savings_usd: "0.04" },
  ],
  active_backend: "qdrant",
  active_retrieval_mode: "hybrid",
  generated_at: "2026-12-13T10:05:00Z",
}

describe("cacheApi", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("decodes live metrics snapshots with decimal strings, bucket totals, and rejects malformed bodies", () => {
    const metrics = decodeCacheMetrics({ ...METRICS_PAYLOAD, unpriced_hits: 2 })

    expect(metrics.estimatedSavingsUsd).toBe(0.05)
    expect(metrics.unpricedHits).toBe(2)
    expect(metrics.hitsByTier).toEqual({ exact: 10, hybrid: 5 })
    expect(metrics.categories).toHaveLength(1)
    expect(metrics.categories[0]).toMatchObject({ category: "semi_static", entries: 12, pinnedEntries: 2, avgTtlSeconds: 3600 })
    expect(metrics.timeline).toEqual([
      {
        bucketStart: "2026-12-13T10:00:00Z",
        hits: 12,
        misses: 3,
        savingsUsd: 0.04,
        localSavingsUsd: 0.04,
        upstreamHits: 0,
        upstreamSavingsUsd: 0,
      },
    ])
    expect(metrics.activeBackend).toBe("qdrant")
    expect(metrics.activeRetrievalMode).toBe("hybrid")
    expect(metrics.activeScope).toBe("account")
    expect(decodeCacheMetrics({ ...METRICS_PAYLOAD, active_scope: "project_private_write" }).activeScope).toBe("project_private_write")
    expect(() => decodeCacheMetrics(null)).toThrow()
    expect(() => decodeCacheMetrics({ total_lookups: 0 })).toThrow()
  })

  it("fetches project cache metrics for the shared usage window and formats operator labels", async () => {
    const stub = installFetchStub(() => ok(METRICS_PAYLOAD))
    const controller = new AbortController()

    await getProjectCacheMetrics(PROJECT_ALPHA_ID, "90d", controller.signal)
    await getProjectCacheMetrics(PROJECT_ALPHA_ID)

    expect(stub.requests.map((req) => req.url)).toEqual([
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window=90d`,
      `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window=24h`,
    ])
    expect(stub.requests[0]?.signal).toBe(controller.signal)
    expect([formatBytes(0), formatBytes(512), formatBytes(2048), formatBytes(2 * 1_048_576), formatBytes(2 * 1_073_741_824)])
      .toEqual(["0 B", "512 B", "2.0 KB", "2.0 MB", "2.00 GB"])
    expect([formatPercent(0.754), formatPercent(Number.NaN, 0)]).toEqual(["75.4%", "0%"])
    expect([formatBackendLabel("sqlite"), formatBackendLabel("qdrant")]).toEqual(["SQLite", "Qdrant"])
    expect([formatRetrievalModeLabel("exact_only"), formatRetrievalModeLabel("bm25")]).toEqual(["Exact only", "Keyword"])
    expect(categoryHint("evergreen")).toBe("Docs, specs, and reference answers")
  })

  it("lists project cache entries with filter query params, normalizes kinds, and rejects malformed envelopes", async () => {
    const stub = installFetchStub(() => ok({
      items: [
        { entry_id: "e1", kind: "exact", label: "python asyncio", scope: "project:a:p", provider: "tavily", category: "evergreen", sub_category: "docs", pinned: true, hit_count: 4, payload_bytes: 512, age_seconds: 90, cached_limit: 5, created_at: "2026-12-13T10:00:00Z", expires_at: "2026-12-13T11:00:00Z", last_accessed_at: "2026-12-13T10:01:30Z" },
        { entry_id: "e2", kind: "document", label: "https://docs.python.org", scope: "project:a:p", provider: "exa", category: "semi_static", sub_category: null, pinned: false, hit_count: 1, payload_bytes: 1024, age_seconds: 30, max_chars: 8000, created_at: "2026-12-13T10:00:00Z", expires_at: "2026-12-13T11:00:00Z", last_accessed_at: "2026-12-13T10:00:30Z" },
      ],
      total: 2,
    }))
    const controller = new AbortController()
    const page = await listProjectCacheEntries(
      PROJECT_ALPHA_ID,
      { limit: 25, offset: 25, kind: "search", category: "evergreen", pinnedOnly: true, queryFilter: "  asyncio  " },
      controller.signal,
    )

    expect(stub.requests[0]?.url).toBe(`/api/v1/projects/${PROJECT_ALPHA_ID}/cache/entries?limit=25&offset=25&kind=search&category=evergreen&pinned_only=true&query_filter=asyncio`)
    expect(stub.requests[0]?.signal).toBe(controller.signal)
    expect(page.total).toBe(2)
    expect(page.items[0]).toMatchObject({ entryId: "e1", kind: "search", pinned: true, hitCount: 4, payloadBytes: 512, ageSeconds: 90, cachedLimit: 5, maxChars: null })
    expect(page.items[1]).toMatchObject({ entryId: "e2", kind: "fetch", pinned: false, cachedLimit: null, maxChars: 8000 })
    expect([formatEntryKindLabel("search"), formatEntryKindLabel("fetch")]).toEqual(["Search", "Fetch"])
    expect(() => decodeCacheEntriesPage(null)).toThrow()
    expect(() => decodeCacheEntriesPage({ items: [], total: -1 })).toThrow()
  })

  it("pins, deletes, purges with query filters, and sweeps project cache entries", async () => {
    const cleanup = { expired_removed: 2, evicted_removed: 1, purged_removed: 5, vector_removed: 1, freed_bytes: 4096, remaining_entries: 3, remaining_bytes: 1024, ran_at: "2026-12-13T10:05:00Z" }
    const stub = installFetchStub((req) => {
      if (req.method === "PATCH") return ok({ entry_id: "e1", pinned: true })
      if (req.method === "DELETE" && req.url.includes("/entries/")) return ok({ entry_id: "e1", deleted: true })
      return ok(cleanup)
    })

    expect(await patchProjectCacheEntry(PROJECT_ALPHA_ID, "e1", true, "search")).toEqual({ entryId: "e1", pinned: true })
    expect(await deleteProjectCacheEntry(PROJECT_ALPHA_ID, "e1", "fetch")).toEqual({ entryId: "e1", deleted: true })
    expect(await purgeProjectCache(PROJECT_ALPHA_ID, { category: "evergreen", tier: "search", urlPrefix: "https://docs.python.org", includePinned: true, expiredOnly: false }))
      .toMatchObject({ purgedRemoved: 5, freedBytes: 4096, ranAt: "2026-12-13T10:05:00Z" })
    expect(await cleanupProjectCache(PROJECT_ALPHA_ID)).toMatchObject({ expiredRemoved: 2, evictedRemoved: 1, remainingEntries: 3 })

    expect(stub.requests[0]).toMatchObject({ method: "PATCH", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/entries/e1?kind=search`, body: { pinned: true } })
    expect(stub.requests[1]).toMatchObject({ method: "DELETE", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/entries/e1?kind=fetch` })
    expect(stub.requests[2]).toMatchObject({ method: "DELETE", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache?category=evergreen&tier=search&url_prefix=https%3A%2F%2Fdocs.python.org&include_pinned=true` })
    expect(stub.requests[3]).toMatchObject({ method: "POST", url: `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/cleanup` })
    expect(() => decodeCacheCleanupResult({})).toThrow()
  })
})
