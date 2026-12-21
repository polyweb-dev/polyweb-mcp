import type { TraceError, TraceOutcome, TraceRouting } from "@/domains/activity"
import { formatCostTotal, providerIdentity } from "@/domains/providers"
import { traceErrorCopy } from "./traceErrorCopy"

const RAW_EXCEPTION = /^[A-Z][A-Za-z0-9]*(?:Error|Exception)$/
const STABLE_CODE = /^[a-z0-9][a-z0-9:_-]{0,63}$/
const MODE_LABELS: Readonly<Record<string, string>> = {
  auto: "Auto",
  prefer: "Prefer",
  require: "Require",
  fanout: "Fan-out",
}

export interface TraceErrorDisplay {
  /** Plain-language reason shown in the UI. */
  message: string
  /** Optional next step; never a raw backend message. */
  hint: string | null
  /** Stable machine code, kept for Technical identifiers only. */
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
  modeLabel: string
  providersText: string | null
  fallbackLabel: string
  tooltip: string
}

function humanizeCode(code: string): string {
  const words = code.replace(/[_.-]+/g, " ").trim()
  return words === "" ? "The request failed" : words.charAt(0).toUpperCase() + words.slice(1)
}

/** Project a trace error into a plain-language reason (never raw codes or backend messages). */
export function formatTraceErrorDisplay(error: TraceError): TraceErrorDisplay {
  const rawType = error.type.trim()
  const rawMessage = error.message.trim()
  if (rawType === "cache_only_miss") return { message: "Not found in cache", hint: null, code: null }
  const code = STABLE_CODE.test(rawType) && !RAW_EXCEPTION.test(rawType) ? rawType : null
  const copy = code !== null ? traceErrorCopy(code) : null
  if (copy !== null) return { message: copy.title, hint: copy.hint, code }
  const hasMessage = rawMessage !== "" && rawMessage !== rawType && !RAW_EXCEPTION.test(rawMessage)
  if (hasMessage) return { message: rawMessage, hint: null, code }
  return { message: code !== null ? humanizeCode(code) : "The request failed", hint: null, code }
}

/** A request charge with at least four decimals, like the per-call prices ($0.0070, not $0.007). */
function formatRequestCost(costUsd: string): string {
  const total = formatCostTotal(costUsd)
  const match = /^(\$[\d,]+)\.(\d+)$/.exec(total)
  return match ? `${match[1]}.${match[2]!.padEnd(4, "0")}` : total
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
    const cost = costUsd !== null ? formatRequestCost(costUsd) : "—"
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

/** Format caller-requested routing for Trace detail. */
export function formatTraceRouting(routing: TraceRouting): TraceRoutingDisplay {
  const modeLabel = modeLabelOf(routing.mode)
  const names = routing.providers.map((id) => providerIdentity(id).name || id).filter(Boolean)
  const providersText = names.length > 0 ? names.join(", ") : null
  const fallbackLabel = routing.fallback ? "Allowed" : "Disabled"
  const detailHead = providersText !== null ? `${modeLabel} (${providersText})` : modeLabel
  return { modeLabel, providersText, fallbackLabel, tooltip: `Requested routing: ${detailHead} · Fallback ${fallbackLabel.toLowerCase()}` }
}
