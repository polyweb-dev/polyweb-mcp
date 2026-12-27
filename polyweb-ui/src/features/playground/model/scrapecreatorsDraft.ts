/**
 * Pure ScrapeCreators Playground draft state, incompatible-option clearing,
 * pre-dispatch credit ceiling / paid opt-in calculation, and strict option
 * serialization for `providerOptions.scrapecreators`.
 */
import type { ProjectSettings } from "@/domains/settings"
import {
  defaultPlatformForMode,
  defaultResourceFor,
  findScrapeCreatorsRoute,
  inferFetchPlatformFromUrl,
  isBlockedOption,
  optionKindFor,
  SCRAPECREATORS_CACHE_MAX_AGE_VALUES,
  SCRAPECREATORS_DEFAULT_CREDIT_USD,
  SCRAPECREATORS_STANDARD_TIMEOUT_MS,
  SCRAPECREATORS_TRANSCRIPT_TIMEOUT_MS,
  type ScrapeCreatorsCacheMaxAge,
  type ScrapeCreatorsMode,
  type ScrapeCreatorsRouteSpec,
} from "./scrapecreatorsCatalog"
import { inferFetchResourceFromUrl } from "./scrapecreatorsUrlInfer"

export interface ScrapeCreatorsPolicy {
  maxCreditsPerCall: number
  multiCreditEnabled: boolean
  paidTranscriptEnabled: boolean
  upstreamCacheEnabled: boolean
}

export const DEFAULT_SCRAPECREATORS_POLICY: ScrapeCreatorsPolicy = {
  maxCreditsPerCall: 1,
  multiCreditEnabled: false,
  paidTranscriptEnabled: false,
  upstreamCacheEnabled: false,
}

export type ScrapeCreatorsFilterValue = string | number | boolean

export interface ScrapeCreatorsDraft {
  mode: ScrapeCreatorsMode
  platform: string
  resource: string
  /** True after the user manually selects a resource; cleared when switching platform or mode. */
  resourceManuallySet?: boolean
  filters: Record<string, ScrapeCreatorsFilterValue>
  cursor: string
  page: string
  cacheMaxAge: ScrapeCreatorsCacheMaxAge | ""
  routingMode: "require" | "prefer"
  allowFallback: boolean
  paidOptInConfirmed: boolean
}

export interface ScrapeCreatorsCostSummary {
  maxCredits: number
  estimatedUsd: number
  isMultiCredit: boolean
  isPaidTranscript: boolean
  requiresPaidOptIn: boolean
  hasLongTranscriptNotice: boolean
  timeoutMs: number
  policyWarnings: string[]
}

function readBoolField(settings: ProjectSettings, id: string, fallback: boolean): boolean {
  const val = settings.fields.find((field) => field.id === id)?.effectiveValue
  return typeof val === "boolean" ? val : fallback
}

function readNumberField(settings: ProjectSettings, id: string, fallback: number): number {
  const val = settings.fields.find((field) => field.id === id)?.effectiveValue
  return typeof val === "number" && Number.isFinite(val) && val >= 1 ? val : fallback
}

/** Extract the project's effective ScrapeCreators execution guardrails. */
export function policyFromProjectSettings(settings: ProjectSettings | null | undefined): ScrapeCreatorsPolicy {
  if (!settings) return DEFAULT_SCRAPECREATORS_POLICY
  return {
    maxCreditsPerCall: readNumberField(settings, "execution.scrapecreators_max_credits_per_call", 1),
    multiCreditEnabled: readBoolField(settings, "execution.scrapecreators_multi_credit_enabled", false),
    paidTranscriptEnabled: readBoolField(settings, "execution.scrapecreators_paid_transcript_enabled", false),
    upstreamCacheEnabled: readBoolField(settings, "execution.scrapecreators_upstream_cache_enabled", false),
  }
}

function validInferredFetchResource(platform: string, fetchUrl: string): string | null {
  const candidate = inferFetchResourceFromUrl(platform, fetchUrl)
  return candidate && findScrapeCreatorsRoute("fetch", platform, candidate) ? candidate : null
}

export function createScrapeCreatorsDraft(mode: ScrapeCreatorsMode, fetchUrl = ""): ScrapeCreatorsDraft {
  const inferred = mode === "fetch" ? inferFetchPlatformFromUrl(fetchUrl) : null
  const platform = inferred ?? defaultPlatformForMode(mode)
  const resource =
    (mode === "fetch" && inferred ? validInferredFetchResource(inferred, fetchUrl) : null) ??
    defaultResourceFor(mode, platform)
  return {
    mode,
    platform,
    resource,
    resourceManuallySet: false,
    filters: {},
    cursor: "",
    page: "",
    cacheMaxAge: "",
    routingMode: "require",
    allowFallback: false,
    paidOptInConfirmed: false,
  }
}

export function resolveDraftRoute(draft: ScrapeCreatorsDraft): ScrapeCreatorsRouteSpec | null {
  return findScrapeCreatorsRoute(draft.mode, draft.platform, draft.resource)
}

function filterCompatible(
  route: ScrapeCreatorsRouteSpec,
  key: string,
  value: ScrapeCreatorsFilterValue,
): boolean {
  if (isBlockedOption(key) || !route.options.includes(key)) return false
  const allowed = route.enums[key]
  if (allowed && allowed.length > 0 && typeof value === "string") {
    return allowed.includes(value)
  }
  return true
}

function retainCompatibleFilters(
  prev: Record<string, ScrapeCreatorsFilterValue>,
  nextRoute: ScrapeCreatorsRouteSpec | null,
): Record<string, ScrapeCreatorsFilterValue> {
  if (!nextRoute) return {}
  const retained: Record<string, ScrapeCreatorsFilterValue> = {}
  for (const [key, value] of Object.entries(prev)) {
    if (filterCompatible(nextRoute, key, value)) retained[key] = value
  }
  return retained
}

/** Switch Search <-> Fetch and clear all operation-incompatible filters, cursor, page, and opt-in. */
export function setDraftOperation(
  draft: ScrapeCreatorsDraft,
  nextMode: ScrapeCreatorsMode,
  fetchUrl = "",
): ScrapeCreatorsDraft {
  if (draft.mode === nextMode) return draft
  const fresh = createScrapeCreatorsDraft(nextMode, fetchUrl)
  return {
    ...fresh,
    routingMode: draft.routingMode,
    allowFallback: draft.allowFallback,
  }
}

function applyPlatformAndResource(
  draft: ScrapeCreatorsDraft,
  platform: string,
  resource: string,
  resourceManuallySet: boolean,
): ScrapeCreatorsDraft {
  const nextRoute = findScrapeCreatorsRoute(draft.mode, platform, resource)
  return {
    ...draft,
    platform,
    resource,
    resourceManuallySet,
    filters: retainCompatibleFilters(draft.filters, nextRoute),
    cursor: "",
    page: "",
    cacheMaxAge: nextRoute?.supportsCacheMaxAge ? draft.cacheMaxAge : "",
    paidOptInConfirmed: false,
  }
}

/** Switch platform, pick its default resource, and clear incompatible options, cursor, and opt-in. */
export function setDraftPlatform(draft: ScrapeCreatorsDraft, nextPlatform: string): ScrapeCreatorsDraft {
  if (draft.platform === nextPlatform) return draft
  return applyPlatformAndResource(draft, nextPlatform, defaultResourceFor(draft.mode, nextPlatform), false)
}

/** Switch resource on the current platform, clearing cursor/page and any incompatible filters. */
export function setDraftResource(draft: ScrapeCreatorsDraft, nextResource: string): ScrapeCreatorsDraft {
  if (draft.resource === nextResource && draft.resourceManuallySet) return draft
  return applyPlatformAndResource(draft, draft.platform, nextResource, true)
}

/** Update one route filter, clearing mutually exclusive partners and resetting paid opt-in. */
export function setDraftFilter(
  draft: ScrapeCreatorsDraft,
  key: string,
  value: ScrapeCreatorsFilterValue | null,
): ScrapeCreatorsDraft {
  if (isBlockedOption(key)) return draft
  const route = resolveDraftRoute(draft)
  const nextFilters = { ...draft.filters }
  const isCleared = value === null || value === "" || value === false
  if (isCleared) {
    delete nextFilters[key]
  } else {
    nextFilters[key] = value
    for (const [left, right] of route?.exclusive ?? []) {
      if (left === key) delete nextFilters[right]
      if (right === key) delete nextFilters[left]
    }
  }
  return { ...draft, filters: nextFilters, paidOptInConfirmed: false }
}

/** Sync Fetch platform and canonical resource when the user pastes a URL. */
export function syncDraftWithFetchUrl(draft: ScrapeCreatorsDraft, url: string): ScrapeCreatorsDraft {
  if (draft.mode !== "fetch") return draft
  const inferredPlatform = inferFetchPlatformFromUrl(url)
  if (!inferredPlatform) return draft
  const inferredResource = validInferredFetchResource(inferredPlatform, url)
  if (inferredPlatform !== draft.platform) {
    return applyPlatformAndResource(
      draft,
      inferredPlatform,
      inferredResource ?? defaultResourceFor("fetch", inferredPlatform),
      false,
    )
  }
  if (!draft.resourceManuallySet && inferredResource && inferredResource !== draft.resource) {
    return applyPlatformAndResource(draft, inferredPlatform, inferredResource, false)
  }
  return draft
}

export function setDraftCursor(draft: ScrapeCreatorsDraft, cursor: string): ScrapeCreatorsDraft {
  return { ...draft, cursor, ...(cursor.trim() ? { page: "" } : {}) }
}

export function setDraftPage(draft: ScrapeCreatorsDraft, page: string): ScrapeCreatorsDraft {
  return { ...draft, page, ...(page.trim() ? { cursor: "" } : {}) }
}

export function setDraftCacheMaxAge(draft: ScrapeCreatorsDraft, raw: string): ScrapeCreatorsDraft {
  const valid = (SCRAPECREATORS_CACHE_MAX_AGE_VALUES as readonly string[]).includes(raw)
  return { ...draft, cacheMaxAge: valid ? (raw as ScrapeCreatorsCacheMaxAge) : "" }
}

/** Keep a draft synchronized with the active Playground mode. */
export function alignDraftMode(
  draft: ScrapeCreatorsDraft,
  mode: ScrapeCreatorsMode,
  fetchUrl: string,
): ScrapeCreatorsDraft {
  return draft.mode === mode ? draft : setDraftOperation(draft, mode, fetchUrl)
}

export interface ScrapeCreatorsDraftActions {
  setScPlatform: (platform: string) => void
  setScResource: (resource: string) => void
  setScFilter: (key: string, value: ScrapeCreatorsFilterValue | null) => void
  setScCursor: (cursor: string) => void
  setScPage: (page: string) => void
  setScCacheMaxAge: (value: string) => void
  setScRoutingMode: (routingMode: "require" | "prefer") => void
  setScAllowFallback: (allowFallback: boolean) => void
  setScPaidOptInConfirmed: (paidOptInConfirmed: boolean) => void
}

/** Build controller setters bound to one React state updater and active mode. */
export function createScrapeCreatorsDraftActions(
  update: (fn: (prev: ScrapeCreatorsDraft) => ScrapeCreatorsDraft) => void,
  mode: ScrapeCreatorsMode,
  fetchUrl: string,
): ScrapeCreatorsDraftActions {
  const aligned = (fn: (draft: ScrapeCreatorsDraft) => ScrapeCreatorsDraft) =>
    update((prev) => fn(alignDraftMode(prev, mode, fetchUrl)))
  return {
    setScPlatform: (platform) => aligned((draft) => setDraftPlatform(draft, platform)),
    setScResource: (resource) => aligned((draft) => setDraftResource(draft, resource)),
    setScFilter: (key, value) => aligned((draft) => setDraftFilter(draft, key, value)),
    setScCursor: (cursor) => update((prev) => setDraftCursor(prev, cursor)),
    setScPage: (page) => update((prev) => setDraftPage(prev, page)),
    setScCacheMaxAge: (value) => update((prev) => setDraftCacheMaxAge(prev, value)),
    setScRoutingMode: (routingMode) => update((prev) => ({ ...prev, routingMode })),
    setScAllowFallback: (allowFallback) => update((prev) => ({ ...prev, allowFallback })),
    setScPaidOptInConfirmed: (paidOptInConfirmed) => update((prev) => ({ ...prev, paidOptInConfirmed })),
  }
}

function routeIsPaidTranscript(
  route: ScrapeCreatorsRouteSpec,
  filters: Record<string, ScrapeCreatorsFilterValue>,
): boolean {
  if (route.aiMode === "ai_only_long_paid") return true
  if (route.aiMode === "fallback_ai_long_paid") return filters.use_ai_as_fallback === true
  if (route.aiMode === "short_free_long_paid") {
    return !route.options.includes("get_transcript") || filters.get_transcript === true
  }
  return false
}

function collectPolicyWarnings(
  cost: { maxCredits: number; isMultiCredit: boolean; isPaidTranscript: boolean },
  draft: ScrapeCreatorsDraft,
  policy: ScrapeCreatorsPolicy,
): string[] {
  const warnings: string[] = []
  if (cost.isMultiCredit && !policy.multiCreditEnabled) {
    warnings.push("Multi-credit ScrapeCreators calls are disabled in Project Settings → ScrapeCreators.")
  }
  if (cost.maxCredits > policy.maxCreditsPerCall) {
    warnings.push(
      `Exceeds this project's ${policy.maxCreditsPerCall}-credit per-call cap (requires up to ${cost.maxCredits} credits).`,
    )
  }
  if (cost.isPaidTranscript && !policy.paidTranscriptEnabled) {
    warnings.push("Paid AI transcription is disabled in Project Settings → ScrapeCreators.")
  }
  if (draft.cacheMaxAge !== "" && !policy.upstreamCacheEnabled) {
    warnings.push("ScrapeCreators upstream freshness cache reads are disabled in Project Settings → ScrapeCreators.")
  }
  return warnings
}

/** Pre-dispatch credit ceiling, estimated USD, paid opt-in requirement, timeout, and policy warnings. */
export function computeScrapeCreatorsCost(
  draft: ScrapeCreatorsDraft,
  policy: ScrapeCreatorsPolicy = DEFAULT_SCRAPECREATORS_POLICY,
  unitUsd = SCRAPECREATORS_DEFAULT_CREDIT_USD,
): ScrapeCreatorsCostSummary {
  const route = resolveDraftRoute(draft)
  if (!route) {
    return {
      maxCredits: 1,
      estimatedUsd: unitUsd,
      isMultiCredit: false,
      isPaidTranscript: false,
      requiresPaidOptIn: false,
      hasLongTranscriptNotice: false,
      timeoutMs: SCRAPECREATORS_STANDARD_TIMEOUT_MS,
      policyWarnings: [],
    }
  }
  let maxCredits = route.baseCredits
  for (const mult of route.multipliers) {
    if (draft.filters[mult.option] === true && mult.credits > maxCredits) {
      maxCredits = mult.credits
    }
  }
  const isMultiCredit = maxCredits > 1
  const isPaidTranscript = routeIsPaidTranscript(route, draft.filters)
  const requiresPaidOptIn = isMultiCredit || isPaidTranscript
  const hasLongTranscriptNotice = route.options.includes("allow_long_transcription")
  const timeoutMs =
    route.deadlineProfile === "transcript"
      ? SCRAPECREATORS_TRANSCRIPT_TIMEOUT_MS
      : SCRAPECREATORS_STANDARD_TIMEOUT_MS
  return {
    maxCredits,
    estimatedUsd: Number((maxCredits * unitUsd).toPrecision(10)),
    isMultiCredit,
    isPaidTranscript,
    requiresPaidOptIn,
    hasLongTranscriptNotice,
    timeoutMs,
    policyWarnings: collectPolicyWarnings({ maxCredits, isMultiCredit, isPaidTranscript }, draft, policy),
  }
}

function coerceOptionValue(
  route: ScrapeCreatorsRouteSpec,
  key: string,
  value: ScrapeCreatorsFilterValue,
): unknown {
  const kind = optionKindFor(route, key)
  if (kind === "boolean") return value === true ? true : undefined
  if (kind === "integer" || kind === "number") {
    const parsed = typeof value === "number" ? value : Number(String(value).trim())
    if (!Number.isFinite(parsed)) return undefined
    return kind === "integer" ? Math.trunc(parsed) : parsed
  }
  const text = String(value).trim()
  return text === "" ? undefined : text
}

function applyPaginationAndCache(
  payload: Record<string, unknown>,
  route: ScrapeCreatorsRouteSpec,
  draft: ScrapeCreatorsDraft,
): void {
  const cursor = draft.cursor.trim()
  if (route.supportsCursor && cursor !== "") payload.cursor = cursor
  const pageRaw = draft.page.trim()
  const pageNum = pageRaw === "" ? Number.NaN : Number(pageRaw)
  if (route.supportsPage && Number.isInteger(pageNum) && pageNum >= 1) payload.page = pageNum
  if (route.supportsCacheMaxAge && draft.cacheMaxAge !== "") payload.cache_max_age = draft.cacheMaxAge
}

/** Serialize the active draft into the strict `providerOptions.scrapecreators` wire object. */
export function buildScrapeCreatorsProviderOptions(draft: ScrapeCreatorsDraft): Record<string, unknown> {
  const route = resolveDraftRoute(draft)
  const payload: Record<string, unknown> = { platform: draft.platform }
  if (draft.resource) payload.resource = draft.resource
  if (!route) return payload
  for (const [key, raw] of Object.entries(draft.filters)) {
    if (!filterCompatible(route, key, raw)) continue
    const coerced = coerceOptionValue(route, key, raw)
    if (coerced !== undefined) payload[key] = coerced
  }
  applyPaginationAndCache(payload, route, draft)
  return payload
}
