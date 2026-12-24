/** Domain contracts for project-scoped cache entries, purges, and cleanup sweeps. */
import type { CacheOrigin, CacheVolatilityTier } from "@/shared/lib/cacheProvenance"

export type CacheEntryKind = "search" | "fetch"
export interface CacheEntryRecord {
  entryId: string; kind: CacheEntryKind; label: string; scope: string; provider: string
  origin?: CacheOrigin
  category: CacheVolatilityTier; subCategory: string | null; pinned: boolean
  hitCount: number; payloadBytes: number; ageSeconds: number
  cachedLimit: number | null; maxChars: number | null
  createdAt: string; expiresAt: string; lastAccessedAt: string
}
export interface CacheEntriesPage { items: CacheEntryRecord[]; total: number }
export interface CacheEntriesQuery {
  limit?: number; offset?: number; kind?: CacheEntryKind; category?: CacheVolatilityTier; pinnedOnly?: boolean; queryFilter?: string
}
export interface CachePurgeFilter {
  category?: CacheVolatilityTier; tier?: "search" | "exact" | "semantic" | "fetch" | "url"; urlPrefix?: string; includePinned?: boolean; expiredOnly?: boolean
}
export interface CacheCleanupResult {
  expiredRemoved: number; evictedRemoved: number; purgedRemoved: number; vectorRemoved: number
  freedBytes: number; remainingEntries: number; remainingBytes: number; ranAt: string
}
export const formatEntryKindLabel = (kind: CacheEntryKind): string => (kind === "fetch" ? "Fetch" : "Search")
