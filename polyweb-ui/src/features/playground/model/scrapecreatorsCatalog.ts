/**
 * Pure declarative catalog of ScrapeCreators Search (40 routes, 15 platforms)
 * and Fetch (164 routes, 30 platforms) operations derived from the backend's
 * pinned route descriptor table.
 */
import catalogJson from "./scrapecreatorsCatalogData.json"

export type ScrapeCreatorsMode = "search" | "fetch"
export type ScrapeCreatorsAiMode =
  | "none"
  | "native_only"
  | "short_free_long_paid"
  | "ai_only_long_paid"
  | "fallback_ai_long_paid"

export interface ScrapeCreatorsMultiplier {
  option: string
  credits: number
}

export interface ScrapeCreatorsRouteSpec {
  routeId: string
  platform: string
  resource: string
  baseCredits: number
  aiMode: ScrapeCreatorsAiMode
  multipliers: readonly ScrapeCreatorsMultiplier[]
  deadlineProfile: "standard" | "transcript"
  supportsCacheMaxAge: boolean
  supportsCursor: boolean
  supportsPage: boolean
  options: readonly string[]
  required: readonly string[]
  anyOf: readonly (readonly string[])[]
  exclusive: readonly (readonly [string, string])[]
  enums: Readonly<Record<string, readonly string[]>>
  defaultForUrl: boolean
}

interface RawRoute {
  id: string
  p: string
  r: string
  cr?: number
  ai?: string
  mult?: [string, number][]
  dl?: string
  cache?: number
  cur?: number
  pg?: number
  opts?: string[]
  req?: string[]
  any?: string[][]
  excl?: [string, string][]
  en?: Record<string, string[]>
  def?: number
}

interface RawCatalog {
  defaultSearchResources: Record<string, string>
  hostToPlatform: Record<string, string>
  searchRoutes: RawRoute[]
  fetchRoutes: RawRoute[]
}

const RAW = catalogJson as unknown as RawCatalog

export const SCRAPECREATORS_CACHE_MAX_AGE_VALUES = ["1d", "3d", "7d", "14d", "30d"] as const
export type ScrapeCreatorsCacheMaxAge = (typeof SCRAPECREATORS_CACHE_MAX_AGE_VALUES)[number]
export const SCRAPECREATORS_DEFAULT_CREDIT_USD = 0.00188
export const SCRAPECREATORS_STANDARD_TIMEOUT_MS = 45_000
export const SCRAPECREATORS_TRANSCRIPT_TIMEOUT_MS = 100_000

const PLATFORM_LABELS: Readonly<Record<string, string>> = {
  amazon: "Amazon",
  apple_music: "Apple Music",
  bluesky: "Bluesky",
  cosmos: "Cosmos",
  facebook: "Facebook",
  flickr: "Flickr",
  github: "GitHub",
  google: "Google",
  instagram: "Instagram",
  kick: "Kick",
  komi: "Komi",
  kwai: "Kwai",
  linkbio: "Lnk.Bio",
  linkedin: "LinkedIn",
  linkme: "Link.me",
  linktree: "Linktree",
  pillar: "Pillar",
  pinterest: "Pinterest",
  reddit: "Reddit",
  rumble: "Rumble",
  snapchat: "Snapchat",
  soundcloud: "SoundCloud",
  spotify: "Spotify",
  telegram: "Telegram",
  threads: "Threads",
  tiktok: "TikTok",
  truthsocial: "Truth Social",
  twitch: "Twitch",
  twitter: "X / Twitter",
  youtube: "YouTube",
}

const BOOLEAN_OPTIONS = new Set([
  "trim",
  "get_ad_details",
  "keyword_only",
  "include_extras",
  "include_replies",
  "download_media",
  "get_transcript",
  "original_audio",
  "use_ai_as_fallback",
  "allow_long_transcription",
  "include_pinned",
  "require_play_counts",
  "include_play_count",
  "allow_estimated",
  "get_business_hours",
  "include_gated_profile",
])

const NUMBER_OPTIONS = new Set([
  "start_time",
  "end_time",
  "lat",
  "lng",
  "radius_km",
  "min_price",
  "max_price",
  "year",
  "count",
])

const INTEGER_OPTIONS = new Set(["start_time", "end_time", "year", "count"])

export type ScrapeCreatorsOptionKind = "boolean" | "number" | "integer" | "enum" | "text"

function hydrateRoute(raw: RawRoute): ScrapeCreatorsRouteSpec {
  return {
    routeId: raw.id,
    platform: raw.p,
    resource: raw.r,
    baseCredits: raw.cr ?? 1,
    aiMode: (raw.ai as ScrapeCreatorsAiMode | undefined) ?? "none",
    multipliers: (raw.mult ?? []).map(([option, credits]) => ({ option, credits })),
    deadlineProfile: raw.dl === "transcript" ? "transcript" : "standard",
    supportsCacheMaxAge: raw.cache === 1,
    supportsCursor: raw.cur === 1,
    supportsPage: raw.pg === 1,
    options: raw.opts ?? [],
    required: raw.req ?? [],
    anyOf: raw.any ?? [],
    exclusive: raw.excl ?? [],
    enums: raw.en ?? {},
    defaultForUrl: raw.def === 1,
  }
}

function indexByPlatform(routes: readonly ScrapeCreatorsRouteSpec[]): ReadonlyMap<string, readonly ScrapeCreatorsRouteSpec[]> {
  const map = new Map<string, ScrapeCreatorsRouteSpec[]>()
  for (const route of routes) {
    const list = map.get(route.platform)
    if (list) list.push(route)
    else map.set(route.platform, [route])
  }
  return map
}

const SEARCH_ROUTES: readonly ScrapeCreatorsRouteSpec[] = RAW.searchRoutes.map(hydrateRoute)
const FETCH_ROUTES: readonly ScrapeCreatorsRouteSpec[] = RAW.fetchRoutes.map(hydrateRoute)
const SEARCH_BY_PLATFORM = indexByPlatform(SEARCH_ROUTES)
const FETCH_BY_PLATFORM = indexByPlatform(FETCH_ROUTES)

export const SEARCH_PLATFORMS: readonly string[] = [...SEARCH_BY_PLATFORM.keys()]
export const FETCH_PLATFORMS: readonly string[] = [...FETCH_BY_PLATFORM.keys()]

export function platformsForMode(mode: ScrapeCreatorsMode): readonly string[] {
  return mode === "search" ? SEARCH_PLATFORMS : FETCH_PLATFORMS
}

export function routesForPlatform(mode: ScrapeCreatorsMode, platform: string): readonly ScrapeCreatorsRouteSpec[] {
  const index = mode === "search" ? SEARCH_BY_PLATFORM : FETCH_BY_PLATFORM
  return index.get(platform) ?? []
}

export function findScrapeCreatorsRoute(
  mode: ScrapeCreatorsMode,
  platform: string,
  resource: string,
): ScrapeCreatorsRouteSpec | null {
  return routesForPlatform(mode, platform).find((route) => route.resource === resource) ?? null
}

export function defaultPlatformForMode(mode: ScrapeCreatorsMode): string {
  return mode === "search" ? "google" : "instagram"
}

const PREFERRED_FETCH_DEFAULTS = [
  "post",
  "video",
  "profile",
  "track",
  "pin",
  "repository",
  "link_in_bio",
  "ad",
  "shop",
  "album",
  "channel",
] as const

export function defaultResourceFor(mode: ScrapeCreatorsMode, platform: string): string {
  const routes = routesForPlatform(mode, platform)
  if (mode === "search") {
    const explicit = RAW.defaultSearchResources[platform]
    if (explicit && routes.some((route) => route.resource === explicit)) return explicit
  } else {
    const urlDefaults = routes.filter((route) => route.defaultForUrl)
    for (const candidate of PREFERRED_FETCH_DEFAULTS) {
      if (urlDefaults.some((route) => route.resource === candidate)) return candidate
    }
    if (urlDefaults[0]) return urlDefaults[0].resource
  }
  return routes[0]?.resource ?? ""
}

export function inferFetchPlatformFromUrl(rawUrl: string): string | null {
  const trimmed = rawUrl.trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    const host = parsed.hostname.toLowerCase()
    return RAW.hostToPlatform[host] ?? RAW.hostToPlatform[host.replace(/^www\./, "")] ?? null
  } catch {
    return null
  }
}

export function formatPlatformLabel(platform: string): string {
  return PLATFORM_LABELS[platform] ?? formatSlugLabel(platform)
}

export function formatSlugLabel(slug: string): string {
  const words = slug.replace(/_/g, " ").trim()
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : ""
}

export function optionKindFor(route: ScrapeCreatorsRouteSpec, option: string): ScrapeCreatorsOptionKind {
  if (BOOLEAN_OPTIONS.has(option)) return "boolean"
  if (INTEGER_OPTIONS.has(option)) return "integer"
  if (NUMBER_OPTIONS.has(option)) return "number"
  if (route.enums[option] && route.enums[option].length > 0) return "enum"
  return "text"
}

/** `allow_long_transcription` has no enforceable upstream duration cap and is always blocked. */
export function isBlockedOption(option: string): boolean {
  return option === "allow_long_transcription"
}

const SENSITIVE_FACT_KEY = /(?:api[_-]?key|token|secret|authorization|credit[_-]?count|credits?[_-]?remaining|vendor[_-]?body|diagnostic)/i

function formatScalarFact(val: unknown): string | null {
  if (typeof val === "string" && val !== "" && val.length <= 120) return val
  if (typeof val === "number" && Number.isFinite(val)) return val.toLocaleString("en-US")
  if (typeof val === "boolean") return val ? "Yes" : "No"
  return null
}

/** Extract up to `limit` safe scalar key/value pairs from normalized provider metadata. */
export function extractSafeMetadataFacts(
  raw: Record<string, unknown> | undefined,
  skipKeys: ReadonlySet<string>,
  limit = 6,
): [string, string][] {
  if (!raw) return []
  const rows: [string, string][] = []
  for (const [key, val] of Object.entries(raw)) {
    if (skipKeys.has(key) || SENSITIVE_FACT_KEY.test(key)) continue
    const formatted = formatScalarFact(val)
    if (formatted !== null) rows.push([formatSlugLabel(key), formatted])
    if (rows.length >= limit) break
  }
  return rows
}
