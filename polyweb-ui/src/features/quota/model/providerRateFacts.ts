import type { LimitRateWindow, ProviderAuthLimits } from "@/domains/dashboard"
import { callsText, formatQuotaCount } from "./usdDisplay"
import { groupDigits } from "./numberText"

interface ProviderRateFact {
  label: string
  value: string
  note: string | null
}

const RATE_WINDOW_ORDER = ["1s", "1m", "1h", "1d"]
const WINDOW_WORD: Record<string, string> = { "1s": "second", "1m": "minute", "1h": "hour", "1d": "day" }
const RATE_UNIT_WORD: Record<string, string> = { requests: "requests", urls: "URLs" }
/** Plain words for the rate scope, so no raw enum reaches the popover. */
const SCOPE_WORD: Record<string, string> = {
  key: "per key",
  ip: "per IP address",
  team: "per team",
  org: "per organization",
}

function knownLimit(value: string | null | undefined): string | null {
  if (value === null || value === undefined) return null
  const text = value.trim()
  return text === "" || text.toLowerCase() === "unknown" || text === "n/a" ? null : text
}

function rateWindowOf(windows: LimitRateWindow[]): LimitRateWindow | null {
  for (const window of RATE_WINDOW_ORDER) {
    const entry = windows.find((item) => item.window === window && knownLimit(item.limit) !== null)
    if (entry !== undefined) return entry
  }
  return null
}

/** "(per key)" for a known rate scope, else no note. */
function scopeNote(rawScope: string | null | undefined): string | null {
  const scopeKey = knownLimit(rawScope)
  const scope = scopeKey === null ? null : (SCOPE_WORD[scopeKey.toLowerCase()] ?? null)
  return scope === null ? null : "(" + scope + ")"
}

function operationWindows(auth: ProviderAuthLimits, operation: "search" | "fetch"): LimitRateWindow[] {
  return auth[operation]?.rate?.windows ?? []
}

function rateFact(
  windows: LimitRateWindow[],
  wholeRequests: boolean,
  label: string,
): ProviderRateFact | null {
  const entry = rateWindowOf(windows)
  const limit = entry === null ? null : knownLimit(entry.limit)
  if (entry === null || limit === null) return null
  const count = wholeRequests && entry.unit === "requests" ? callsText(limit) : limit
  if (count === null) return null
  const unit = RATE_UNIT_WORD[entry.unit] ?? entry.unit
  const window = WINDOW_WORD[entry.window] ?? entry.window
  return {
    label,
    value: count + " " + unit + " per " + window,
    note: scopeNote(entry.scope),
  }
}

/** Rate facts for one provider, keeping per-operation ceilings distinct. */
export function providerRateFacts(
  auth: ProviderAuthLimits,
  providerId: string | undefined,
  wholeRequests: boolean,
): ProviderRateFact[] {
  if (
    providerId === "exa" ||
    providerId === "youcom" ||
    (providerId === "keenable" && auth.auth_mode === "keyless")
  ) {
    const perOperation = [
      rateFact(operationWindows(auth, "search"), wholeRequests, "Search rate limit"),
      rateFact(operationWindows(auth, "fetch"), wholeRequests, "Fetch rate limit"),
    ].filter((fact): fact is ProviderRateFact => fact !== null)
    if (perOperation.length > 0) return perOperation
  }
  const rate = rateFact(auth.detail?.rate_windows ?? [], wholeRequests, "Rate limit")
  return rate === null ? [] : [rate]
}

const SHORT_PERIOD: Record<string, string> = { "1s": "/s", "1m": "/min" }
const SHORT_UNIT: Record<string, string> = { requests: "req", urls: "URLs" }

function compactAmount(raw: string | null | undefined, unit: string, whole: boolean): string | null {
  const text = knownLimit(raw)
  const num = text === null ? null : (whole && unit === "requests" ? callsText(text) : formatQuotaCount(text))
  return num === null ? null : groupDigits(num)
}

const ratioText = (rem: string | null, lim: string) => (rem && rem !== lim ? `${rem}/${lim}` : lim)

function shortWindowOf(windows: LimitRateWindow[]): LimitRateWindow | null {
  return windows.find((i) => i.window === "1s" && knownLimit(i.limit) !== null) ?? windows.find((i) => i.window === "1m" && knownLimit(i.limit) !== null) ?? null
}

function formatShortCeiling(entry: LimitRateWindow, whole: boolean, withUnit = true): string | null {
  const [period, lim] = [SHORT_PERIOD[entry.window], compactAmount(entry.limit, entry.unit, whole)]
  if (!period || !lim) return null
  const rem = compactAmount(entry.remaining, entry.unit, whole)
  const unit = withUnit || entry.unit === "urls" ? ` ${SHORT_UNIT[entry.unit] ?? entry.unit}` : ""
  return `${ratioText(rem, lim)}${unit}${period}`
}

const tavilyMinute = (auth: ProviderAuthLimits) =>
  (auth.detail?.rate_windows.length ? auth.detail.rate_windows : operationWindows(auth, "search")).find((i) => i.window === "1m")

function tavilyCeiling(auth: ProviderAuthLimits, override?: string): string[] {
  const minute = tavilyMinute(auth)
  const lim = compactAmount(override ?? (auth.auth_mode === "keyless" ? null : minute?.limit), "requests", true)
  if (!lim) return []
  const rem = override && knownLimit(override) !== knownLimit(minute?.limit) ? null : compactAmount(minute?.remaining, "requests", true)
  return [`${ratioText(rem, lim)} req/min`]
}

function splitCeilings(search: LimitRateWindow | null, fetch: LimitRateWindow | null, whole: boolean): string[] | null {
  if (!search || !fetch || (search.limit === fetch.limit && search.window === fetch.window && search.unit === fetch.unit)) return null
  const [s, f] = [formatShortCeiling(search, whole, false), formatShortCeiling(fetch, whole, false)]
  return s && f ? [`Search ${s}`, `Fetch ${f}`] : null
}

const fetchShort = (auth: ProviderAuthLimits) =>
  auth.fetch?.supported && auth.fetch.transport_available ? shortWindowOf(operationWindows(auth, "fetch")) : null

/** Compact `1s`/`1m` ceiling strings for the Key balances Limits column. */
export function compactRateCeilings(auth: ProviderAuthLimits, providerId: string, whole: boolean, override?: string): string[] {
  if (providerId === "tavily") return tavilyCeiling(auth, override)
  const [search, fetch] = [shortWindowOf(operationWindows(auth, "search")), fetchShort(auth)]
  const split = splitCeilings(search, fetch, whole)
  if (split) return split
  const single = search ?? fetch ?? shortWindowOf(auth.detail?.rate_windows ?? [])
  const text = single ? formatShortCeiling(single, whole) : null
  return text === null ? [] : [text]
}
