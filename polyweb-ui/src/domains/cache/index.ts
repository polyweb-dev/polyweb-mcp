/** Public entry of the Cache domain. */
export {
  cleanupProjectCache, deleteProjectCacheEntry, getProjectCacheMetrics,
  listProjectCacheEntries, patchProjectCacheEntry, purgeProjectCache,
} from "./api/cacheApi"
export {
  classifySystemCacheQuery, cleanupSystemCache, getSystemCacheConfig,
  testSystemCacheConnection, updateSystemCacheConfig,
} from "./api/systemCacheApi"
export { getProjectCacheModels, testProjectCacheModelConnection, updateProjectCacheModels } from "./api/projectCacheModelsApi"
export { categoryHint, formatBackendLabel, formatBytes, formatPercent, formatRetrievalModeLabel } from "./model/metrics"
export { formatEntryKindLabel } from "./model/entries"
export {
  CACHE_BACKENDS, CACHE_RETRIEVAL_MODES, CACHE_TEST_TARGETS, CACHE_VAULT_SLOTS,
  CLASSIFIER_BACKENDS, EMBEDDING_BACKENDS, RERANK_BACKENDS,
} from "./model/systemCacheTypes"
export { PROJECT_CACHE_MODEL_SLOTS } from "./model/projectCacheModelsTypes"
export {
  CLASSIFIER_PRESETS, EMBEDDING_PRESETS, RERANK_BACKEND_OPTIONS, RERANK_PRESETS,
  classifierBackendLabel, classifierOptions, matchClassifierPreset, matchEmbeddingPreset, matchRerankPreset, rerankBackendLabel,
} from "./model/cacheModelCatalog"
export { ENDPOINT_URL_ERROR, formatMs, humanizeCacheText, isValidEndpointUrl, redactSecrets } from "./model/cacheText"
export { CachePresetSelect } from "./ui/CachePresetSelect"
export { CacheSecretSlot } from "./ui/CacheSecretSlot"
export { CacheTestBadge } from "./ui/CacheTestBadge"
export type {
  CacheBackendKind, CacheCategoryStats, CacheMetricsSnapshot, CacheRetrievalMode, CacheScope,
  CacheTimeBucket, CacheVolatilityTier, CacheWindowHours,
} from "./model/metrics"
export type { CacheCleanupResult, CacheEntriesPage, CacheEntriesQuery, CacheEntryKind, CacheEntryRecord, CachePurgeFilter } from "./model/entries"
export type {
  CacheApiKeyFields, CacheClassifyRequest, CacheClassifyResponse, CacheCleanupResult as SystemCacheCleanupResult,
  CacheClearKeyFields, CacheConnectionTestRequest, CacheConnectionTestResponse, CacheProbeState, CacheSecretSlotsStatus,
  CacheSystemConfigResponse, CacheSystemConfigUpdate, CacheTestTarget, CacheVaultSlot,
  ClassifierBackendKind, EmbeddingBackendKind, RerankBackendKind, SystemCacheConfig,
} from "./model/systemCacheTypes"
export type {
  ProjectCacheModelOverrides, ProjectCacheModelProbeRequest, ProjectCacheModelSlot,
  ProjectCacheModelsResponse, ProjectCacheModelsSystemDefaults, ProjectCacheModelsUpdate,
} from "./model/projectCacheModelsTypes"
export type { CachePreset, ClassifierEndpoint, RerankEndpoint } from "./model/cacheModelCatalog"
