/** HTTP client and wire decoders for project cache metrics, entries, purges, and cleanup endpoints. */
import { requestJson } from "@/shared/api/client"
import { parseCacheOrigin } from "@/shared/lib/cacheProvenance"
import type { UsageWindow } from "@/shared/lib/usageWindow"
import { asRecord, decodeList, decodeOne, readEnum, readFlag, readInt, readString, type JsonRecord } from "@/shared/api/decode"
import {
  CACHE_BACKENDS, CACHE_RETRIEVAL_MODES, CACHE_SCOPES, CACHE_VOLATILITY_TIERS,
  type CacheCategoryStats, type CacheMetricsSnapshot, type CacheTimeBucket,
} from "../model/metrics"
import type {
  CacheCleanupResult, CacheEntriesPage, CacheEntriesQuery, CacheEntryKind, CacheEntryRecord, CachePurgeFilter,
} from "../model/entries"

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

const numOr = (r: JsonRecord, key: string, fallback = 0): number => toFiniteNumber(r[key]) ?? fallback
const strOr = (r: JsonRecord, key: string): string => readString(r, key) ?? ""
const decodeOptList = <T>(raw: unknown, decode: (item: unknown) => T | null, label: string): T[] =>
  Array.isArray(raw) ? decodeList(raw, decode, label) : []
const cacheBase = (projectId: string): string => `/api/v1/projects/${encodeURIComponent(projectId)}/cache`

function withQuery(path: string, pairs: ReadonlyArray<readonly [string, string | number | boolean | undefined]>): string {
  const params = new URLSearchParams()
  for (const [k, v] of pairs) if (v !== undefined && v !== false && v !== "") params.set(k, String(v))
  return params.size > 0 ? `${path}?${params.toString()}` : path
}
const entryPath = (id: string, entryId: string, kind?: CacheEntryKind): string =>
  withQuery(`${cacheBase(id)}/entries/${encodeURIComponent(entryId)}`, [["kind", kind]])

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
  const upstreamHits = numOr(r, "upstream_hits")
  const hits = numOr(r, "exact_hits") + numOr(r, "semantic_hits") + numOr(r, "bm25_hits") +
    numOr(r, "hybrid_hits") + numOr(r, "url_hits") + upstreamHits
  const savingsUsd = numOr(r, "savings_usd")
  const upstreamSavingsUsd = numOr(r, "upstream_savings_usd")
  const localSavingsUsd = toFiniteNumber(r.local_savings_usd) ?? Math.max(0, savingsUsd - upstreamSavingsUsd)
  const unpricedHits = numOr(r, "unpriced_hits")
  return {
    bucketStart, hits, upstreamHits, misses: numOr(r, "misses"),
    savingsUsd, localSavingsUsd, upstreamSavingsUsd,
    ...(unpricedHits > 0 ? { unpricedHits } : {}),
  }
}

function decodeOriginMetrics(d: JsonRecord, totalHits: number, hitsByTier: Record<string, number>) {
  const upstreamHits = toFiniteNumber(d.upstream_hits) ?? hitsByTier.upstream ?? 0
  const localHits = toFiniteNumber(d.local_hits) ?? Math.max(0, totalHits - upstreamHits)
  const estimatedSavingsUsd = numOr(d, "estimated_savings_usd")
  const upstreamSavingsUsd = numOr(d, "upstream_savings_usd")
  const localSavingsUsd = toFiniteNumber(d.local_savings_usd) ?? Math.max(0, estimatedSavingsUsd - upstreamSavingsUsd)
  const avgHitLatencyMs = numOr(d, "avg_hit_latency_ms")
  return {
    localHits, upstreamHits, estimatedSavingsUsd, localSavingsUsd, upstreamSavingsUsd,
    avgHitLatencyMs,
    avgLocalHitLatencyMs: toFiniteNumber(d.avg_local_hit_latency_ms) ?? avgHitLatencyMs,
    avgUpstreamHitLatencyMs: numOr(d, "avg_upstream_hit_latency_ms"),
  }
}

function decodeMetricsRecord(raw: unknown): CacheMetricsSnapshot | null {
  const d = asRecord(raw)
  if (d === null || readString(d, "generated_at") === null || toFiniteNumber(d.total_lookups) === null) return null
  const totalHits = numOr(d, "total_hits")
  const hitsByTier = readNumMap(d, "hits_by_tier")
  return {
    totalLookups: numOr(d, "total_lookups"), totalHits,
    totalMisses: numOr(d, "total_misses"), totalBypasses: numOr(d, "total_bypasses"),
    hitRate: numOr(d, "hit_rate"), hitsByTier,
    ...decodeOriginMetrics(d, totalHits, hitsByTier),
    unpricedHits: numOr(d, "unpriced_hits"),
    quotaCallsAvoided: numOr(d, "quota_calls_avoided"),
    avgMissLatencyMs: numOr(d, "avg_miss_latency_ms"),
    speedupFactor: toFiniteNumber(d.speedup_factor),
    storageEntries: numOr(d, "storage_entries"), storageBytes: numOr(d, "storage_bytes"),
    maxCacheBytes: numOr(d, "max_cache_bytes", 536_870_912),
    headHitShare: numOr(d, "head_hit_share"), oneHitTailRatio: numOr(d, "one_hit_tail_ratio"),
    categories: decodeOptList(d.categories, decodeCategory, "cache categories"),
    timeline: decodeOptList(d.timeline, decodeBucket, "cache timeline"),
    activeBackend: readEnum(d, "active_backend", CACHE_BACKENDS) ?? "sqlite",
    activeRetrievalMode: readEnum(d, "active_retrieval_mode", CACHE_RETRIEVAL_MODES) ?? "exact_only",
    activeScope: readEnum(d, "active_scope", CACHE_SCOPES) ?? "account",
  }
}

const decodeKind = (k: unknown): CacheEntryKind | null =>
  k === "search" || k === "exact" ? "search" : k === "fetch" || k === "document" ? "fetch" : null

function decodeEntryRecord(raw: unknown): CacheEntryRecord | null {
  const r = asRecord(raw)
  if (r === null) return null
  const entryId = readString(r, "entry_id"), kind = decodeKind(r.kind), label = readString(r, "label"), category = readEnum(r, "category", CACHE_VOLATILITY_TIERS)
  if (!entryId || kind === null || label === null || category === null) return null
  return {
    entryId, kind, label, category, scope: strOr(r, "scope"), provider: strOr(r, "provider"),
    origin: parseCacheOrigin(readString(r, "origin")) ?? "local",
    subCategory: readString(r, "sub_category"), pinned: readFlag(r, "pinned"),
    hitCount: numOr(r, "hit_count"), payloadBytes: numOr(r, "payload_bytes"), ageSeconds: numOr(r, "age_seconds"),
    cachedLimit: readInt(r, "cached_limit"), maxChars: readInt(r, "max_chars"),
    createdAt: strOr(r, "created_at"), expiresAt: strOr(r, "expires_at"), lastAccessedAt: strOr(r, "last_accessed_at"),
  }
}

const decodeAck = (raw: unknown, key: "pinned" | "deleted") => {
  const d = asRecord(raw), entryId = d ? readString(d, "entry_id") : null
  return d !== null && entryId !== null && typeof d[key] === "boolean" ? { entryId, flag: d[key] } : null
}

/** Decode one project cache metrics snapshot payload, rejecting malformed envelopes. */
export const decodeCacheMetrics = (raw: unknown): CacheMetricsSnapshot =>
  decodeOne(raw, decodeMetricsRecord, "cache metrics")

/** Fetch project-scoped cache metrics for the selected time window. */
export async function getProjectCacheMetrics(
  projectId: string, window: UsageWindow = "24h", signal?: AbortSignal
): Promise<CacheMetricsSnapshot> {
  const path = `${cacheBase(projectId)}/metrics?window=${window}`
  return decodeCacheMetrics(await requestJson<unknown>(path, signal === undefined ? {} : { signal }))
}

export const decodeCacheEntriesPage = (raw: unknown): CacheEntriesPage => decodeOne(raw, (v) => {
  const d = asRecord(v), total = d ? readInt(d, "total") : null
  return d !== null && Array.isArray(d.items) && total !== null && total >= 0 ? { items: decodeList(d.items, decodeEntryRecord, "cache entries"), total } : null
}, "cache entries page")
export const decodeCacheCleanupResult = (raw: unknown): CacheCleanupResult => decodeOne(raw, (v) => {
  const d = asRecord(v), ranAt = d ? readString(d, "ran_at") : null
  return d !== null && ranAt !== null ? {
    expiredRemoved: numOr(d, "expired_removed"), evictedRemoved: numOr(d, "evicted_removed"),
    purgedRemoved: numOr(d, "purged_removed"), vectorRemoved: numOr(d, "vector_removed"),
    freedBytes: numOr(d, "freed_bytes"), remainingEntries: numOr(d, "remaining_entries"), remainingBytes: numOr(d, "remaining_bytes"), ranAt,
  } : null
}, "cache cleanup result")
export const listProjectCacheEntries = async (projectId: string, query: CacheEntriesQuery = {}, signal?: AbortSignal): Promise<CacheEntriesPage> =>
  decodeCacheEntriesPage(await requestJson<unknown>(
    withQuery(`${cacheBase(projectId)}/entries`, [["limit", query.limit], ["offset", query.offset || undefined], ["kind", query.kind], ["category", query.category], ["pinned_only", query.pinnedOnly], ["query_filter", query.queryFilter?.trim()]]),
    signal === undefined ? {} : { signal },
  ))
export const patchProjectCacheEntry = async (projectId: string, entryId: string, pinned: boolean, kind?: CacheEntryKind): Promise<{ entryId: string; pinned: boolean }> => {
  const ack = decodeOne(await requestJson<unknown>(entryPath(projectId, entryId, kind), { method: "PATCH", body: JSON.stringify({ pinned }) }), (v) => decodeAck(v, "pinned"), "cache entry pin")
  return { entryId: ack.entryId, pinned: ack.flag }
}
export const deleteProjectCacheEntry = async (projectId: string, entryId: string, kind?: CacheEntryKind): Promise<{ entryId: string; deleted: boolean }> => {
  const ack = decodeOne(await requestJson<unknown>(entryPath(projectId, entryId, kind), { method: "DELETE" }), (v) => decodeAck(v, "deleted"), "cache entry delete")
  return { entryId: ack.entryId, deleted: ack.flag }
}
export const purgeProjectCache = async (projectId: string, filter: CachePurgeFilter = {}): Promise<CacheCleanupResult> =>
  decodeCacheCleanupResult(await requestJson<unknown>(withQuery(cacheBase(projectId), [["category", filter.category], ["tier", filter.tier], ["url_prefix", filter.urlPrefix?.trim()], ["include_pinned", filter.includePinned], ["expired_only", filter.expiredOnly]]), { method: "DELETE" }))
export const cleanupProjectCache = async (projectId: string): Promise<CacheCleanupResult> =>
  decodeCacheCleanupResult(await requestJson<unknown>(`${cacheBase(projectId)}/cleanup`, { method: "POST" }))
