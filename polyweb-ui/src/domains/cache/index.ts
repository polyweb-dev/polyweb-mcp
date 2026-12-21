/** Public entry of the Cache domain. */
export {
  cleanupProjectCache, deleteProjectCacheEntry, getProjectCacheMetrics,
  listProjectCacheEntries, patchProjectCacheEntry, purgeProjectCache,
} from "./api/cacheApi"
export {
  classifySystemCacheQuery, cleanupSystemCache, getSystemCacheConfig,
  updateSystemCacheConfig,
} from "./api/systemCacheApi"
export { categoryHint, formatBackendLabel, formatBytes, formatPercent, formatRetrievalModeLabel } from "./model/metrics"
export { formatEntryKindLabel } from "./model/entries"
export { CACHE_RETRIEVAL_MODES, CACHE_VAULT_SLOTS } from "./model/systemCacheTypes"
export { humanizeCacheText } from "./model/cacheText"
export type {
  CacheBackendKind, CacheCategoryStats, CacheMetricsSnapshot, CacheRetrievalMode, CacheScope,
  CacheTimeBucket, CacheVolatilityTier,
} from "./model/metrics"
export type { CacheCleanupResult, CacheEntriesPage, CacheEntriesQuery, CacheEntryKind, CacheEntryRecord, CachePurgeFilter } from "./model/entries"
export type {
  CacheApiKeyFields, CacheClassifyResponse, CacheCleanupResult as SystemCacheCleanupResult,
  CacheClearKeyFields, CacheSecretSlotsStatus,
  CacheSystemConfigResponse, CacheSystemConfigUpdate, CacheVaultSlot, ClassifierBackendKind,
  SystemCacheConfig,
} from "./model/systemCacheTypes"
