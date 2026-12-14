import type { LimitRateWindow, ProviderAuthLimits } from "@/domains/dashboard"
import { callsText } from "./usdDisplay"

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
