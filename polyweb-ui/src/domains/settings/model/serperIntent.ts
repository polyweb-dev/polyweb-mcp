/**
 * Serper search-intent routing: the project's SystemOne classifier endpoint,
 * model, thresholds and write-only vault key status, plus the live probe.
 */

/** Serper verticals the classifier can route a search to. */
export const SERPER_SEARCH_TYPES = [
  "search",
  "news",
  "images",
  "videos",
  "scholar",
  "patents",
  "shopping",
  "places",
  "maps",
] as const

export type SerperSearchType = (typeof SERPER_SEARCH_TYPES)[number]

/** Endpoint the backend uses when neither the project nor the system sets one. */
export const DEFAULT_SERPER_INTENT_BASE_URL = "https://openrouter.ai"

/** Bounds the backend enforces on the two numeric fields. */
export const SERPER_INTENT_LIMITS = {
  minConfidence: { min: 0, max: 1 },
  timeoutMs: { min: 100, max: 5000 },
} as const

/** Secret-safe project view of `GET /serper-intent/config`; it never holds a key. */
export interface SerperIntentConfig {
  projectId: string
  /** Project settings revision; every write must echo it. */
  revision: number
  systemRevision: number
  enabled: boolean
  /** Effective endpoint override (project, else system), `null` for the default. */
  baseUrl: string | null
  /** Endpoint the classifier calls after every fallback. */
  effectiveBaseUrl: string
  model: string
  minConfidence: number
  timeoutMs: number
  baseUrlOverride: string | null
  systemBaseUrl: string | null
  /** A project key is stored for the effective endpoint origin. */
  apiKeyConfigured: boolean
  /** A system-wide key is stored. */
  systemApiKeyConfigured: boolean
}

/**
 * One `PUT /serper-intent/config` body. Absent fields stay as stored; `null`
 * on `base_url` drops the project override. `api_key` and `clear_api_key`
 * need `credentials.manage_private` and exclude each other.
 */
export interface SerperIntentConfigUpdate {
  expected_revision: number
  enabled?: boolean
  base_url?: string | null
  model?: string
  min_confidence?: number
  timeout_ms?: number
  api_key?: string
  clear_api_key?: boolean
}

/** One ephemeral `POST /serper-intent/test-connection` body; nothing is stored. */
export interface SerperIntentTestRequest {
  base_url?: string | null
  model?: string
  min_confidence?: number
  timeout_ms?: number
  query?: string
  /** Inline key to try instead of the stored one; needs `credentials.manage_private`. */
  api_key?: string
}

/** Sanitized probe outcome; `detail` is safe to show. */
export interface SerperIntentTestResult {
  ok: boolean
  latencyMs: number
  detail: string
  selectedSearchType: SerperSearchType | null
  confidence: number | null
  model: string | null
  testedAt: string
}
