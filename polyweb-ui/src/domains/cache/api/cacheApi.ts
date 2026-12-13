/** HTTP client and wire decoders for `GET /api/v1/projects/{project_id}/cache/metrics`. */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeList, decodeOne, readEnum, readString, type JsonRecord } from "@/shared/api/decode"
import {
  CACHE_BACKENDS, CACHE_RETRIEVAL_MODES, CACHE_VOLATILITY_TIERS,
  type CacheCategoryStats, type CacheMetricsSnapshot, type CacheTimeBucket, type CacheWindowHours,
} from "../model/metrics"

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

const numOr = (r: JsonRecord, key: string, fallback = 0): number => toFiniteNumber(r[key]) ?? fallback
const decodeOptList = <T>(raw: unknown, decode: (item: unknown) => T | null, label: string): T[] =>
  Array.isArray(raw) ? decodeList(raw, decode, label) : []

function readNumMap(record: JsonRecord, key: string): Record<string, number> {
  const out: Record<string, number> = {}
  for (const [k, raw] of Object.entries(asRecord(record[key]) ?? {})) {
    const n = toFiniteNumber(raw)
    if (n !== null) out[k] = n
  }
  return out
}

function decodeCategory(raw: unknown): CacheCategoryStats | null {
  const r = asRecord(raw)
  const category = r ? readEnum(r, "category", CACHE_VOLATILITY_TIERS) : null
  if (r === null || category === null) return null
  return {
    category, entries: numOr(r, "entries"), pinnedEntries: numOr(r, "pinned_entries"),
    payloadBytes: numOr(r, "payload_bytes"), hits: numOr(r, "hits"), misses: numOr(r, "misses"),
    hitRate: numOr(r, "hit_rate"), avgTtlSeconds: numOr(r, "avg_ttl_seconds"),
  }
}

function decodeBucket(raw: unknown): CacheTimeBucket | null {
  const r = asRecord(raw)
  const bucketStart = r ? readString(r, "bucket_start") : null
  if (r === null || bucketStart === null) return null
  const hits = numOr(r, "exact_hits") + numOr(r, "semantic_hits") + numOr(r, "bm25_hits") +
    numOr(r, "hybrid_hits") + numOr(r, "url_hits")
  return { bucketStart, hits, misses: numOr(r, "misses"), savingsUsd: numOr(r, "savings_usd") }
}

function decodeMetricsRecord(raw: unknown): CacheMetricsSnapshot | null {
  const d = asRecord(raw)
  if (d === null || readString(d, "generated_at") === null || toFiniteNumber(d.total_lookups) === null) return null
  return {
    totalLookups: numOr(d, "total_lookups"), totalHits: numOr(d, "total_hits"),
    totalMisses: numOr(d, "total_misses"), totalBypasses: numOr(d, "total_bypasses"),
    hitRate: numOr(d, "hit_rate"), hitsByTier: readNumMap(d, "hits_by_tier"),
    estimatedSavingsUsd: numOr(d, "estimated_savings_usd"), quotaCallsAvoided: numOr(d, "quota_calls_avoided"),
    avgHitLatencyMs: numOr(d, "avg_hit_latency_ms"), avgMissLatencyMs: numOr(d, "avg_miss_latency_ms"),
    speedupFactor: toFiniteNumber(d.speedup_factor),
    storageEntries: numOr(d, "storage_entries"), storageBytes: numOr(d, "storage_bytes"),
    maxCacheBytes: numOr(d, "max_cache_bytes", 536_870_912),
    headHitShare: numOr(d, "head_hit_share"), oneHitTailRatio: numOr(d, "one_hit_tail_ratio"),
    categories: decodeOptList(d.categories, decodeCategory, "cache categories"),
    timeline: decodeOptList(d.timeline, decodeBucket, "cache timeline"),
    activeBackend: readEnum(d, "active_backend", CACHE_BACKENDS) ?? "sqlite",
    activeRetrievalMode: readEnum(d, "active_retrieval_mode", CACHE_RETRIEVAL_MODES) ?? "exact_only",
  }
}

/** Decode one project cache metrics snapshot payload, rejecting malformed envelopes. */
export const decodeCacheMetrics = (raw: unknown): CacheMetricsSnapshot =>
  decodeOne(raw, decodeMetricsRecord, "cache metrics")

/** Fetch project-scoped cache metrics for the selected time window. */
export async function getProjectCacheMetrics(
  projectId: string, windowHours: CacheWindowHours = 24, signal?: AbortSignal
): Promise<CacheMetricsSnapshot> {
  const path = `/api/v1/projects/${encodeURIComponent(projectId)}/cache/metrics?window_hours=${windowHours}`
  return decodeCacheMetrics(await requestJson<unknown>(path, signal === undefined ? {} : { signal }))
}
