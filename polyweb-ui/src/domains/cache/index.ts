/** Public entry of the Cache domain. */
export { getProjectCacheMetrics } from "./api/cacheApi"
export { categoryHint, formatBackendLabel, formatBytes, formatPercent, formatRetrievalModeLabel } from "./model/metrics"
export type {
  CacheBackendKind, CacheCategoryStats, CacheMetricsSnapshot, CacheRetrievalMode,
  CacheTimeBucket, CacheVolatilityTier, CacheWindowHours,
} from "./model/metrics"
