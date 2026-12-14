import type { TraceError, TraceOutcome, TraceRouting } from "@/domains/activity"
import { formatCostTotal, providerIdentity } from "@/domains/providers"

const RAW_EXCEPTION = /^[A-Z][A-Za-z0-9]*(?:Error|Exception)$/
const STABLE_CODE = /^[a-z0-9][a-z0-9:_-]{0,63}$/
const MODE_LABELS: Readonly<Record<string, string>> = {
  auto: "Auto",
  prefer: "Prefer",
  require: "Require",
  fanout: "Fan-out",
}

export interface TraceErrorDisplay {
  message: string
  code: string | null
}

export interface TraceBillingDisplay {
  primary: string
  secondary: string | null
  detailText: string
  srLabel: string | null
  tooltip: string
  muted: boolean
}

export interface TraceRoutingDisplay {
  compact: string
  modeLabel: string
  providersText: string | null
  fallbackLabel: string
  tooltip: string
}

function humanizeCode(code: string): string {
  const words = code.replace(/[_.-]+/g, " ").trim()
  return words === "" ? "The request failed" : words.charAt(0).toUpperCase() + words.slice(1)
}

/** Project a trace error into a user-facing reason plus optional stable code (never raw exceptions). */
export function formatTraceErrorDisplay(error: TraceError): TraceErrorDisplay {
  const rawType = error.type.trim()
  const rawMessage = error.message.trim()
  if (rawType === "cache_only_miss") return { message: "Not found in cache", code: null }
  const code = STABLE_CODE.test(rawType) && !RAW_EXCEPTION.test(rawType) ? rawType : null
  const hasMessage = rawMessage !== "" && rawMessage !== rawType && !RAW_EXCEPTION.test(rawMessage)
  if (hasMessage) return { message: rawMessage, code }
  return { message: code !== null ? humanizeCode(code) : "The request failed", code }
}

/** Format billing status and USD charge for the Activity list and Trace Detail. */
export function formatTraceBilling(
  billed: boolean | null,
  costUsd: string | null,
  outcome: TraceOutcome
): TraceBillingDisplay {
  if (billed === false) {
    return { primary: "$0", secondary: "Unbilled", detailText: "$0 Unbilled", srLabel: null, tooltip: "Confirmed unbilled ($0)", muted: false }
  }
  if (billed === true) {
    const cost = costUsd !== null ? formatCostTotal(costUsd) : "—"
    if (cost !== "—") {
      return { primary: cost, secondary: null, detailText: `${cost} Billed`, srLabel: null, tooltip: `Billed ${cost}`, muted: false }
    }
    return { primary: "Billed", secondary: null, detailText: "Billed", srLabel: null, tooltip: "Billed (exact cost unavailable)", muted: false }
  }
  const uncertain = outcome === "error"
  return {
    primary: "—",
    secondary: null,
    detailText: uncertain ? "Billing uncertain" : "—",
    srLabel: uncertain ? "Billing uncertain" : null,
    tooltip: uncertain ? "Billing uncertain (upstream outcome not confirmed)" : "Billing not recorded",
    muted: !uncertain,
  }
}

function modeLabelOf(mode: string): string {
  const key = mode.trim().toLowerCase()
  return MODE_LABELS[key] ?? (key === "" ? "Auto" : key.charAt(0).toUpperCase() + key.slice(1))
}

function sameProvider(providers: readonly string[], resolvedProvider: string | null): boolean {
  if (providers.length !== 1 || resolvedProvider === null) return false
  return providerIdentity(providers[0] ?? "").id === providerIdentity(resolvedProvider).id
}

/** Format caller-requested routing concisely for the list and in full for detail. */
export function formatTraceRouting(
  routing: TraceRouting,
  resolvedProvider: string | null
): TraceRoutingDisplay {
  const modeLabel = modeLabelOf(routing.mode)
  const names = routing.providers.map((id) => providerIdentity(id).name || id).filter(Boolean)
  const providersText = names.length > 0 ? names.join(", ") : null
  const fallbackLabel = routing.fallback ? "Allowed" : "Disabled"
  const compactBase =
    providersText !== null && !sameProvider(routing.providers, resolvedProvider)
      ? `${modeLabel}: ${providersText}`
      : modeLabel
  const compact = routing.fallback ? compactBase : `${compactBase} · no fallback`
  const detailHead = providersText !== null ? `${modeLabel} (${providersText})` : modeLabel
  return { compact, modeLabel, providersText, fallbackLabel, tooltip: `Requested routing: ${detailHead} · Fallback ${fallbackLabel.toLowerCase()}` }
}
