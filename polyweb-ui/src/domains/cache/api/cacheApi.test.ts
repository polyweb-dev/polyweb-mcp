import { afterEach, describe, expect, it, vi } from "vitest"
import {
  categoryHint, formatBackendLabel, formatBytes, formatPercent, formatRetrievalModeLabel,
} from "../model/metrics"
import { decodeCacheMetrics, getProjectCacheMetrics } from "./cacheApi"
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
    const metrics = decodeCacheMetrics(METRICS_PAYLOAD)

    expect(metrics.estimatedSavingsUsd).toBe(0.05)
    expect(metrics.hitsByTier).toEqual({ exact: 10, hybrid: 5 })
    expect(metrics.categories).toHaveLength(1)
    expect(metrics.categories[0]).toMatchObject({ category: "semi_static", entries: 12, pinnedEntries: 2, avgTtlSeconds: 3600 })
    expect(metrics.timeline).toEqual([{ bucketStart: "2026-12-13T10:00:00Z", hits: 12, misses: 3, savingsUsd: 0.04 }])
    expect(metrics.activeBackend).toBe("qdrant")
    expect(metrics.activeRetrievalMode).toBe("hybrid")
    expect(() => decodeCacheMetrics(null)).toThrow()
    expect(() => decodeCacheMetrics({ total_lookups: 0 })).toThrow()
  })

  it("fetches project cache metrics with window_hours and formats operator labels", async () => {
    const stub = installFetchStub(() => ok(METRICS_PAYLOAD))
    const controller = new AbortController()

    await getProjectCacheMetrics(PROJECT_ALPHA_ID, 168, controller.signal)

    expect(stub.requests[0]?.url).toBe(`/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics?window_hours=168`)
    expect(stub.requests[0]?.signal).toBe(controller.signal)
    expect([formatBytes(0), formatBytes(512), formatBytes(2048), formatBytes(2 * 1_048_576), formatBytes(2 * 1_073_741_824)])
      .toEqual(["0 B", "512 B", "2.0 KB", "2.0 MB", "2.00 GB"])
    expect([formatPercent(0.754), formatPercent(Number.NaN, 0)]).toEqual(["75.4%", "0%"])
    expect([formatBackendLabel("sqlite"), formatBackendLabel("qdrant")]).toEqual(["SQLite", "Qdrant"])
    expect([formatRetrievalModeLabel("exact_only"), formatRetrievalModeLabel("bm25")]).toEqual(["Exact only", "Keyword"])
    expect(categoryHint("evergreen")).toBe("Docs, specs, and reference answers")
  })
})
