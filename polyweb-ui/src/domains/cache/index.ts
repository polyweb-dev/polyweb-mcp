/** Public entry of the Cache domain. */
export {
  cleanupProjectCache, deleteProjectCacheEntry, getProjectCacheMetrics,
  listProjectCacheEntries, patchProjectCacheEntry, purgeProjectCache,
} from "./api/cacheApi"
export { categoryHint, formatBackendLabel, formatBytes, formatPercent, formatRetrievalModeLabel } from "./model/metrics"
export { formatEntryKindLabel } from "./model/entries"
export type {
  CacheBackendKind, CacheCategoryStats, CacheMetricsSnapshot, CacheRetrievalMode, CacheScope,
  CacheTimeBucket, CacheVolatilityTier, CacheWindowHours,
} from "./model/metrics"
export type { CacheCleanupResult, CacheEntriesPage, CacheEntriesQuery, CacheEntryKind, CacheEntryRecord, CachePurgeFilter } from "./model/entries"
